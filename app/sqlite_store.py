"""Zero-dependency SQLite + FTS5 storage backend for standalone and serverless deployments.

Mirrors JobRadar's PostgreSQL schema and API behavior so the app can run permanently
on free-tier single-container hosts or Vercel serverless snapshots without Postgres/Redis.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.categories import PATTERNS, annotate
from app.hunt import canonical_url, name_key

_WRITE_LOCK = threading.Lock()

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS companies (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  ats TEXT NOT NULL,
  slug TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  last_crawled_at TEXT,
  last_successful_crawl_at TEXT,
  last_status TEXT,
  source TEXT,
  created_at TEXT NOT NULL,
  UNIQUE (ats, slug)
);

CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  company_id INTEGER NOT NULL REFERENCES companies(id),
  ext_id TEXT NOT NULL,
  title TEXT NOT NULL,
  location TEXT,
  url TEXT NOT NULL,
  canonical_url TEXT,
  posted_at TEXT,
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  is_active INTEGER NOT NULL DEFAULT 1,
  discovered_live INTEGER NOT NULL DEFAULT 0,
  signals TEXT NOT NULL DEFAULT '{}',
  previous_successful_crawl_at TEXT,
  is_us INTEGER,
  states TEXT NOT NULL DEFAULT '[]',
  remote INTEGER NOT NULL DEFAULT 0,
  reactivated_at TEXT,
  reactivation_count INTEGER NOT NULL DEFAULT 0,
  max_annual_usd REAL,
  max_hourly_usd REAL,
  has_salary INTEGER NOT NULL DEFAULT 0,
  sponsorship_status TEXT NOT NULL DEFAULT 'unknown',
  opt_mentioned INTEGER NOT NULL DEFAULT 0,
  entry_status TEXT NOT NULL DEFAULT 'unknown',
  UNIQUE (company_id, ext_id)
);

CREATE INDEX IF NOT EXISTS idx_jobs_active_seen ON jobs (is_active, is_us, first_seen DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_company ON jobs (company_id, is_active);
CREATE INDEX IF NOT EXISTS idx_jobs_canonical ON jobs (canonical_url);
CREATE INDEX IF NOT EXISTS idx_jobs_posted ON jobs (posted_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS crawl_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  company_id INTEGER NOT NULL REFERENCES companies(id),
  status TEXT NOT NULL,
  jobs_found INTEGER,
  new_jobs INTEGER,
  duration_ms INTEGER,
  error TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workspaces (
  id TEXT PRIMARY KEY,
  token_hash TEXT UNIQUE NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS applications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  company TEXT NOT NULL,
  title TEXT NOT NULL,
  url TEXT NOT NULL,
  canonical_url TEXT NOT NULL,
  company_key TEXT NOT NULL,
  title_key TEXT NOT NULL,
  applied_at TEXT NOT NULL,
  UNIQUE (workspace_id, canonical_url)
);

CREATE INDEX IF NOT EXISTS idx_apps_workspace ON applications (workspace_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_apps_title ON applications (workspace_id, company_key, title_key);

CREATE TABLE IF NOT EXISTS sponsor_history (
  company_id INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year INTEGER NOT NULL,
  filings_count INTEGER NOT NULL,
  record_type TEXT NOT NULL,
  source_url TEXT NOT NULL,
  employer_name TEXT NOT NULL,
  imported_at TEXT NOT NULL,
  PRIMARY KEY (company_id, fiscal_year, record_type, source_url)
);
"""

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts USING fts5(
  title,
  company,
  location,
  content='',
  tokenize='porter unicode61'
);
"""

PAY_UNITS = {
    'year': {'year', 'annual', 'annually', 'annum', '1 year', 'yearly', 'yr', 'yrs'},
    'hour': {'hour', 'hr', 'hrs', 'hourly', '1 hour'},
}

LEVEL_PATTERNS = {
    'newgrad': re.compile(
        r'(new\s*grad|entry[\s-]*level|early[\s-]*career|graduate|university|campus|junior'
        r'|\bassociate\b|\b(i|1)\b\s*$|engineer\s+(i|1)\b|analyst\s+(i|1)\b|developer\s+(i|1)\b)',
        re.I,
    ),
    'intern': re.compile(r'\b(intern|internship|co-?op)\b', re.I),
}
SENIOR_RE = re.compile(r'\b(senior|sr\.?|staff|principal|lead|manager|director|head|vp|architect)\b', re.I)
CATEGORY_PATTERNS = {k: re.compile(p, re.I) for k, p in PATTERNS.items()}


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace('+00:00', 'Z')
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace('+00:00', 'Z')
    except ValueError:
        return text


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _extract_comp_metrics(signals: dict[str, Any]) -> tuple[float | None, float | None, int]:
    ranges = (signals.get('salary') or {}).get('ranges') or []
    max_year = None
    max_hour = None
    for item in ranges:
        currency = (item.get('currency') or '').upper()
        interval = (item.get('interval') or '').lower()
        hi = item.get('max')
        if not isinstance(hi, int | float):
            continue
        if currency in ('USD', '') and interval in PAY_UNITS['year']:
            if max_year is None or hi > max_year:
                max_year = float(hi)
        elif currency in ('USD', '') and interval in PAY_UNITS['hour']:
            if max_hour is None or hi > max_hour:
                max_hour = float(hi)
    return max_year, max_hour, 1 if ranges else 0


def default_sqlite_path() -> Path:
    explicit = os.getenv('SQLITE_PATH')
    if explicit:
        return Path(explicit)
    db_url = os.getenv('DATABASE_URL', '')
    if db_url.startswith('sqlite:///'):
        return Path(db_url[len('sqlite:///'):])
    return Path(__file__).resolve().parent.parent / 'data' / 'jobradar.db'


def use_sqlite() -> bool:
    mode = os.getenv('JOBRADAR_MODE', '').lower()
    if mode == 'sqlite':
        return True
    if mode == 'postgres':
        return False
    db_url = os.getenv('DATABASE_URL', '')
    if db_url.startswith('sqlite:'):
        return True
    if db_url.startswith('postgres'):
        return False
    if os.getenv('SQLITE_PATH'):
        return True
    return default_sqlite_path().exists()


@contextmanager
def connect(db_path: Path | str | None = None):
    path = Path(db_path) if db_path else default_sqlite_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA busy_timeout = 10000')
        conn.execute('PRAGMA foreign_keys = ON')
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str | None = None) -> None:
    with _WRITE_LOCK, connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        try:
            conn.executescript(FTS_SQL)
        except sqlite3.OperationalError:
            pass


def rebuild_fts(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("DELETE FROM jobs_fts")
    except sqlite3.OperationalError:
        return
    rows = conn.execute(
        "SELECT j.id, j.title, c.name AS company, coalesce(j.location, '') AS location "
        "FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.is_active = 1"
    ).fetchall()
    conn.executemany(
        "INSERT INTO jobs_fts (rowid, title, company, location) VALUES (?, ?, ?, ?)",
        [(r['id'], r['title'], r['company'], r['location']) for r in rows],
    )


def upsert_company(conn: sqlite3.Connection, name: str, ats: str, slug: str, source: str = 'seed') -> int:
    now = _iso(_utcnow())
    conn.execute(
        "INSERT INTO companies (name, ats, slug, source, created_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (ats, slug) DO UPDATE SET name = excluded.name, active = 1",
        (name, ats, slug, source, now),
    )
    return conn.execute("SELECT id FROM companies WHERE ats = ? AND slug = ?", (ats, slug)).fetchone()['id']


def upsert_company_jobs(
    conn: sqlite3.Connection,
    company_id: int,
    jobs: list[dict[str, Any]],
    complete: bool = True,
    loc_fn=None,
    enrich_fn=None,
    ats: str = '',
) -> tuple[int, int]:
    """Upsert fetched jobs for a company. Returns (found, new_count)."""
    now = _iso(_utcnow())
    row = conn.execute(
        "SELECT last_successful_crawl_at FROM companies WHERE id = ?", (company_id,)
    ).fetchone()
    previous = row['last_successful_crawl_at'] if row else None
    first = previous is None
    new_count = 0

    for j in jobs:
        loc = loc_fn(ats, j['location'], j.get('raw')) if loc_fn else {'is_us': None, 'states': [], 'remote': False}
        if enrich_fn:
            try:
                signals = enrich_fn(j.get('raw') or {}, j['url'], is_us=loc['is_us'])
            except TypeError:
                signals = enrich_fn(j.get('raw') or {}, j['url'])
        else:
            signals = {}
        max_year, max_hour, has_salary = _extract_comp_metrics(signals)
        sponsorship_status = (signals.get('sponsorship') or {}).get('status') or 'unknown'
        opt_mentioned = 1 if (signals.get('opt') or {}).get('mentioned') else 0
        entry_status = (signals.get('entry_level') or {}).get('status') or 'unknown'
        canon = None
        try:
            canon = canonical_url(j['url'])
        except ValueError:
            canon = j['url'].split('#', 1)[0].rstrip('/')
        posted = _iso(j.get('posted_at'))
        is_us = None if loc['is_us'] is None else (1 if loc['is_us'] else 0)
        remote = 1 if loc['remote'] else 0
        states_json = json.dumps(loc['states'])
        signals_json = json.dumps(signals)

        existing = conn.execute(
            "SELECT id, is_active, reactivation_count, reactivated_at, posted_at "
            "FROM jobs WHERE company_id = ? AND ext_id = ?",
            (company_id, str(j['ext_id'])),
        ).fetchone()
        if existing:
            reactivation_count = existing['reactivation_count'] + (0 if existing['is_active'] else 1)
            reactivated_at = existing['reactivated_at'] if existing['is_active'] else now
            conn.execute(
                """UPDATE jobs SET
                   title = ?, location = ?, url = ?, canonical_url = ?,
                   posted_at = COALESCE(?, posted_at), last_seen = ?, is_active = 1,
                   signals = ?, is_us = ?, states = ?, remote = ?,
                   reactivation_count = ?, reactivated_at = ?,
                   max_annual_usd = ?, max_hourly_usd = ?, has_salary = ?,
                   sponsorship_status = ?, opt_mentioned = ?, entry_status = ?
                   WHERE id = ?""",
                (
                    j['title'], j.get('location'), j['url'], canon,
                    posted, now, signals_json, is_us, states_json, remote,
                    reactivation_count, reactivated_at,
                    max_year, max_hour, has_salary,
                    sponsorship_status, opt_mentioned, entry_status,
                    existing['id'],
                ),
            )
        else:
            conn.execute(
                """INSERT INTO jobs (
                   company_id, ext_id, title, location, url, canonical_url, posted_at,
                   first_seen, last_seen, is_active, discovered_live, signals,
                   previous_successful_crawl_at, is_us, states, remote,
                   max_annual_usd, max_hourly_usd, has_salary,
                   sponsorship_status, opt_mentioned, entry_status
                ) VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    company_id, str(j['ext_id']), j['title'], j.get('location'), j['url'], canon, posted,
                    now, now, 0 if first else 1, signals_json,
                    previous if complete else None, is_us, states_json, remote,
                    max_year, max_hour, has_salary,
                    sponsorship_status, opt_mentioned, entry_status,
                ),
            )
            if not first:
                new_count += 1

    if complete:
        conn.execute(
            "UPDATE jobs SET is_active = 0 WHERE company_id = ? AND is_active = 1 AND last_seen < ?",
            (company_id, now),
        )
    conn.execute(
        "UPDATE companies SET last_successful_crawl_at = ?, last_crawled_at = ?, last_status = 'ok' WHERE id = ?",
        (now, now, company_id),
    )
    return len(jobs), new_count


def record_crawl_run(
    conn: sqlite3.Connection,
    company_id: int,
    status: str,
    jobs_found: int,
    new_jobs: int,
    duration_ms: int,
    error: str | None = None,
) -> None:
    now = _iso(_utcnow())
    if status != 'ok':
        conn.execute(
            "UPDATE companies SET last_crawled_at = ?, last_status = ? WHERE id = ?",
            (now, status, company_id),
        )
    conn.execute(
        "INSERT INTO crawl_runs (company_id, status, jobs_found, new_jobs, duration_ms, error, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (company_id, status, jobs_found, new_jobs, duration_ms, error[:500] if error else None, now),
    )


def _workspace_id_from_auth(conn: sqlite3.Connection, authorization: str | None, required: bool = False) -> str | None:
    from fastapi import HTTPException
    if not authorization:
        if required:
            raise HTTPException(401, 'Connect a private workspace first')
        return None
    if not authorization.startswith('Bearer '):
        raise HTTPException(401, 'Use a Bearer workspace token')
    digest = hashlib.sha256(authorization[7:].encode()).hexdigest()
    row = conn.execute("SELECT id FROM workspaces WHERE token_hash = ?", (digest,)).fetchone()
    if not row:
        raise HTTPException(401, 'Invalid workspace token')
    return row['id']


def create_workspace(db_path: Path | str | None = None) -> dict[str, str]:
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    wid = str(uuid.uuid4())
    with _WRITE_LOCK, connect(db_path) as conn:
        conn.execute(
            "INSERT INTO workspaces (id, token_hash, created_at) VALUES (?, ?, ?)",
            (wid, digest, _iso(_utcnow())),
        )
    return {'workspace_id': wid, 'token': token}


def sync_applications(items, authorization: str | None, db_path: Path | str | None = None) -> dict[str, Any]:
    ids = []
    with _WRITE_LOCK, connect(db_path) as conn:
        wid = _workspace_id_from_auth(conn, authorization, required=True)
        for item in items:
            canon = canonical_url(item.url)
            applied_at = _iso(item.applied_at) or _iso(_utcnow())
            conn.execute(
                """INSERT INTO applications
                   (workspace_id, company, title, url, canonical_url, company_key, title_key, applied_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (workspace_id, canonical_url) DO UPDATE SET
                     company = excluded.company, title = excluded.title,
                     company_key = excluded.company_key, title_key = excluded.title_key""",
                (wid, item.company, item.title, str(item.url), canon,
                 name_key(item.company), name_key(item.title), applied_at),
            )
            row = conn.execute(
                "SELECT id FROM applications WHERE workspace_id = ? AND canonical_url = ?",
                (wid, canon),
            ).fetchone()
            ids.append(row['id'])
    return {'synced': len(ids), 'application_ids': ids}


def list_applications(limit: int, before_id: int | None, authorization: str | None, db_path: Path | str | None = None):
    with connect(db_path) as conn:
        wid = _workspace_id_from_auth(conn, authorization, required=True)
        rows = conn.execute(
            "SELECT id, company, title, url, applied_at FROM applications "
            "WHERE workspace_id = ? AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?",
            (wid, before_id, before_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def delete_application(application_id: int, authorization: str | None, db_path: Path | str | None = None):
    from fastapi import HTTPException
    with _WRITE_LOCK, connect(db_path) as conn:
        wid = _workspace_id_from_auth(conn, authorization, required=True)
        row = conn.execute(
            "SELECT id FROM applications WHERE id = ? AND workspace_id = ?", (application_id, wid)
        ).fetchone()
        if not row:
            raise HTTPException(404, 'Application not found')
        conn.execute("DELETE FROM applications WHERE id = ? AND workspace_id = ?", (application_id, wid))
    return {'removed': application_id}


def _pay_matches(
    signals: dict[str, Any],
    min_comp: float,
    comp_interval: str,
    comp_currency: str,
    keep_unknown: bool,
) -> bool:
    units = PAY_UNITS.get(comp_interval)
    if not units:
        return True
    currency_target = comp_currency.upper()
    ranges = (signals.get('salary') or {}).get('ranges') or []
    known = [
        r for r in ranges
        if (r.get('currency') or '').upper() == currency_target
        and (r.get('interval') or '').lower() in units
        and isinstance(r.get('max'), int | float)
    ]
    if not known:
        return keep_unknown
    return any(float(r['max']) >= min_comp for r in known)


def _available_from_matches(signals: dict[str, Any], available_from: date) -> bool:
    starts = signals.get('start_dates') or []
    if not starts:
        return True
    for item in starts:
        raw_date = item.get('date')
        if not raw_date:
            continue
        try:
            parsed = date.fromisoformat(str(raw_date)[:10])
        except ValueError:
            continue
        if parsed >= available_from:
            return True
        same_or_after = (parsed.year, parsed.month) >= (available_from.year, available_from.month)
        if item.get('precision') == 'month' and same_or_after:
            return True
    return False


def _hydrate_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    app_by_url: dict[str, int],
    app_by_key: set[tuple[str, str]],
) -> dict[str, Any]:
    signals = json.loads(row['signals'] or '{}')
    states = json.loads(row['states'] or '[]')
    canon = row['canonical_url'] or row['url'].split('#', 1)[0].rstrip('/')
    app_id = app_by_url.get(row['url']) or app_by_url.get(canon)
    similar = (name_key(row['company']), name_key(row['title'])) in app_by_key if app_by_key else False

    reposts = [
        dict(r) for r in conn.execute(
            "SELECT id, url, first_seen FROM jobs "
            "WHERE company_id = ? AND title = ? AND coalesce(location, '') = coalesce(?, '') "
            "AND is_active = 0 AND first_seen < ? ORDER BY first_seen DESC LIMIT 5",
            (row['company_id'], row['title'], row['location'], row['first_seen']),
        ).fetchall()
    ]
    history = [
        dict(r) for r in conn.execute(
            "SELECT fiscal_year, filings_count, record_type, source_url, employer_name "
            "FROM sponsor_history WHERE company_id = ?",
            (row['company_id'],),
        ).fetchall()
    ]
    return {
        'id': row['id'],
        'company': row['company'],
        'ats': row['ats'],
        'title': row['title'],
        'location': row['location'],
        'states': states,
        'remote': bool(row['remote']),
        'is_us': None if row['is_us'] is None else bool(row['is_us']),
        'url': row['url'],
        'posted_at': row['posted_at'],
        'first_seen': row['first_seen'],
        'discovered_live': bool(row['discovered_live']),
        'signals': signals,
        'requirements': signals.get('requirements'),
        'salary': signals.get('salary'),
        'sponsorship': signals.get('sponsorship'),
        'opt': signals.get('opt'),
        'entry_level': signals.get('entry_level'),
        'start_dates': signals.get('start_dates'),
        'reactivated_at': row['reactivated_at'],
        'reactivation_count': row['reactivation_count'],
        'possible_repost_of': reposts,
        'applied': (app_id is not None) if app_by_url or app_by_key else None,
        'application_id': app_id,
        'previously_applied_similar': similar if (app_by_url or app_by_key) else None,
        'sponsor_history': history,
    }


def _build_list_jobs_where(
    *,
    q: str,
    location: str,
    us: bool,
    remote: bool,
    level: str,
    hours: int,
    date_field: str,
    company: str,
    sponsorship: str,
    opt_mentioned: bool,
    salary_disclosed: bool,
    sponsor_history_only: bool,
    reactivated_only: bool,
) -> tuple[list[str], list[Any]]:
    cutoff = _iso(_utcnow() - timedelta(hours=hours))
    if date_field == 'posted':
        where = ['j.is_active = 1', 'j.posted_at IS NOT NULL', 'j.posted_at > ?']
    else:
        where = ['j.is_active = 1', 'j.first_seen > ?']
    params: list[Any] = [cutoff]

    if us:
        where.append('j.is_us = 1')
    if remote:
        where.append('j.remote = 1')
    if company:
        where.append('lower(c.name) LIKE ?')
        params.append(f'%{company.strip().lower()}%')
    if location:
        where.append('lower(coalesce(j.location, \'\')) LIKE ?')
        params.append(f'%{location.strip().lower()}%')
    if q:
        where.append('(lower(j.title) LIKE ? OR lower(c.name) LIKE ?)')
        like = f'%{q.strip().lower()}%'
        params.extend([like, like])
    if sponsorship:
        if sponsorship == 'exclude_denied':
            where.append("j.sponsorship_status <> 'not_offered'")
        else:
            where.append('j.sponsorship_status = ?')
            params.append(sponsorship)
    if opt_mentioned:
        where.append('j.opt_mentioned = 1')
    if salary_disclosed:
        where.append('j.has_salary = 1')
    if reactivated_only:
        where.append('j.reactivation_count > 0')
    if level == 'entry_body':
        where.append("j.entry_status = 'entry_evidence'")
    if sponsor_history_only:
        where.append('EXISTS (SELECT 1 FROM sponsor_history h WHERE h.company_id = c.id AND h.filings_count > 0)')
    return where, params


def _row_passes_python_filters(
    row: sqlite3.Row,
    *,
    state_filter: set[str],
    category: str,
    level: str,
    lvl_re,
    applied: str,
    app_by_url: dict[str, int],
    min_comp: float | None,
    comp_interval: str,
    comp_currency: str,
    keep_unknown_pay: bool,
    available_from: date | None,
    requirement: str,
) -> bool:
    from app.categories import matches_category

    if state_filter:
        row_states = set(json.loads(row['states'] or '[]'))
        if not (row_states & state_filter):
            return False
    title = row['title'] or ''
    if level == 'entry_body' and SENIOR_RE.search(title):
        return False
    if lvl_re and (not lvl_re.search(title) or SENIOR_RE.search(title)):
        return False

    canon = row['canonical_url'] or row['url'].split('#', 1)[0].rstrip('/')
    is_applied = (row['url'] in app_by_url) or (canon in app_by_url)
    if applied == 'only' and not is_applied:
        return False
    if applied == 'exclude' and is_applied:
        return False

    signals = json.loads(row['signals'] or '{}')
    if category and not matches_category(title, category, signals.get('department') or ''):
        return False
    if min_comp is not None and not _pay_matches(
        signals, min_comp, comp_interval, comp_currency, keep_unknown_pay
    ):
        return False
    if available_from is not None and not _available_from_matches(signals, available_from):
        return False
    if requirement:
        findings = (signals.get('requirements') or {}).get('findings') or []
        if not any(f.get('type') == requirement for f in findings):
            return False
    return True


def list_jobs_with_total(
    *,
    q: str = '',
    location: str = '',
    state: str = '',
    us: bool = True,
    remote: bool = False,
    level: str = '',
    hours: int = 24,
    date_field: str = 'discovered',
    limit: int = 50,
    before_id: int | None = None,
    before_seen: datetime | None = None,
    category: str = '',
    company: str = '',
    sponsorship: str = '',
    opt_mentioned: bool = False,
    salary_disclosed: bool = False,
    requirement: str = '',
    applied: str = 'all',
    min_comp: float | None = None,
    comp_interval: str = 'year',
    comp_currency: str = 'USD',
    keep_unknown_pay: bool = False,
    sponsor_history_only: bool = False,
    reactivated_only: bool = False,
    available_from: date | None = None,
    sort: str = 'newest_discovered',
    authorization: str | None = None,
    db_path: Path | str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    from fastapi import HTTPException

    valid_reqs = {'experience', 'doctoral_degree', 'work_authorization', 'enrollment', 'graduation_window'}
    if applied not in {'all', 'exclude', 'only'}:
        raise HTTPException(422, 'applied must be all, exclude or only')
    if category and category not in CATEGORY_PATTERNS:
        raise HTTPException(422, 'Unknown job category')
    if sponsorship and sponsorship not in {'offered', 'not_offered', 'unknown', 'conflicting', 'exclude_denied'}:
        raise HTTPException(422, 'Unknown sponsorship status')
    if requirement and requirement not in valid_reqs:
        raise HTTPException(422, 'Unknown requirement type')
    if comp_interval not in PAY_UNITS:
        raise HTTPException(422, 'comp_interval must be year or hour')
    if sort not in {'newest_discovered', 'newest_posted', 'highest_pay'}:
        raise HTTPException(422, 'sort must be newest_discovered, newest_posted, or highest_pay')
    if date_field not in {'discovered', 'posted'}:
        raise HTTPException(422, 'date_field must be discovered or posted')

    base_where, base_params = _build_list_jobs_where(
        q=q, location=location, us=us, remote=remote, level=level, hours=hours,
        date_field=date_field, company=company, sponsorship=sponsorship,
        opt_mentioned=opt_mentioned, salary_disclosed=salary_disclosed,
        sponsor_history_only=sponsor_history_only, reactivated_only=reactivated_only,
    )
    order_map = {
        'newest_discovered': 'j.first_seen DESC, j.id DESC',
        'newest_posted': '(j.posted_at IS NULL) ASC, j.posted_at DESC, j.id DESC',
        'highest_pay': (
            'coalesce(j.max_annual_usd, -1) DESC, coalesce(j.max_hourly_usd, -1) DESC, '
            '(j.posted_at IS NULL) ASC, j.posted_at DESC, j.id DESC'
        ),
    }

    page_where = list(base_where)
    page_params = list(base_params)
    has_cursor = before_id is not None or (sort == 'newest_discovered' and before_seen is not None)
    if sort == 'newest_discovered':
        if before_seen is not None and before_id is not None:
            page_where.append('(j.first_seen < ? OR (j.first_seen = ? AND j.id < ?))')
            iso_seen = _iso(before_seen)
            page_params.extend([iso_seen, iso_seen, before_id])
        elif before_id is not None:
            page_where.append('j.id < ?')
            page_params.append(before_id)
    elif before_id is not None:
        page_where.append('j.id < ?')
        page_params.append(before_id)

    state_filter = {s.strip().upper() for s in state.split(',') if s.strip()} if state else set()
    lvl_re = LEVEL_PATTERNS.get(level) if level in LEVEL_PATTERNS else None
    filter_kwargs = {
        'state_filter': state_filter, 'category': category, 'level': level, 'lvl_re': lvl_re,
        'applied': applied, 'min_comp': min_comp, 'comp_interval': comp_interval,
        'comp_currency': comp_currency, 'keep_unknown_pay': keep_unknown_pay,
        'available_from': available_from, 'requirement': requirement,
    }

    with connect(db_path) as conn:
        wid = _workspace_id_from_auth(conn, authorization, required=applied != 'all')
        app_by_url: dict[str, int] = {}
        app_by_key: set[tuple[str, str]] = set()
        if wid:
            for a in conn.execute(
                "SELECT id, url, canonical_url, company_key, title_key FROM applications WHERE workspace_id = ?",
                (wid,),
            ).fetchall():
                app_by_url[a['url']] = a['id']
                app_by_url[a['canonical_url']] = a['id']
                app_by_key.add((a['company_key'], a['title_key']))
        filter_kwargs['app_by_url'] = app_by_url

        sql = f"""
            SELECT j.*, c.name AS company, c.ats
            FROM jobs j JOIN companies c ON c.id = j.company_id
            WHERE {' AND '.join(page_where)}
            ORDER BY {order_map[sort]}
        """
        results = []
        matched = 0
        for row in conn.execute(sql, page_params).fetchall():
            if not _row_passes_python_filters(row, **filter_kwargs):
                continue
            matched += 1
            if len(results) < limit:
                results.append(_hydrate_row(conn, row, app_by_url, app_by_key))

        if has_cursor:
            total = 0
            count_sql = f"""
                SELECT j.title, j.states, j.url, j.canonical_url, j.signals
                FROM jobs j JOIN companies c ON c.id = j.company_id
                WHERE {' AND '.join(base_where)}
            """
            for row in conn.execute(count_sql, base_params).fetchall():
                if _row_passes_python_filters(row, **filter_kwargs):
                    total += 1
        else:
            total = matched
        return annotate(results), total


def list_jobs(**kwargs) -> list[dict[str, Any]]:
    rows, _ = list_jobs_with_total(**kwargs)
    return rows


def get_job(job_id: int, authorization: str | None = None, db_path: Path | str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException
    with connect(db_path) as conn:
        wid = _workspace_id_from_auth(conn, authorization, required=False)
        app_by_url: dict[str, int] = {}
        app_by_key: set[tuple[str, str]] = set()
        if wid:
            for a in conn.execute(
                "SELECT id, url, canonical_url, company_key, title_key FROM applications WHERE workspace_id = ?",
                (wid,),
            ).fetchall():
                app_by_url[a['url']] = a['id']
                app_by_url[a['canonical_url']] = a['id']
                app_by_key.add((a['company_key'], a['title_key']))
        row = conn.execute(
            "SELECT j.*, c.name AS company, c.ats FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.id = ?",
            (job_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, 'Job not found')
        return annotate([_hydrate_row(conn, row, app_by_url, app_by_key)])[0]


def companies(q: str = '', limit: int = 30, db_path: Path | str | None = None) -> list[dict[str, str]]:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT name FROM companies WHERE active = 1 AND lower(name) LIKE ? ORDER BY name LIMIT ?",
            (f'%{q.lower()}%', limit),
        ).fetchall()
        return [{'name': r['name']} for r in rows]


def coverage(company: str, db_path: Path | str | None = None) -> dict[str, Any]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """SELECT c.id, c.name, c.ats, c.last_status, c.last_crawled_at,
                      SUM(CASE WHEN j.is_active = 1 THEN 1 ELSE 0 END) AS active_jobs
               FROM companies c LEFT JOIN jobs j ON j.company_id = c.id
               WHERE c.active = 1 AND lower(c.name) LIKE ?
               GROUP BY c.id ORDER BY c.name LIMIT 30""",
            (f'%{company.strip().lower()}%',),
        ).fetchall()
        out = [dict(r) for r in rows]
        return {'covered': bool(out), 'companies': out}


def states(
    hours: int = 24 * 7,
    us: bool = True,
    date_field: str = 'discovered',
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    cutoff = _iso(_utcnow() - timedelta(hours=hours))
    date_col = 'j.posted_at IS NOT NULL AND j.posted_at > ?' if date_field == 'posted' else 'j.first_seen > ?'
    where = f'j.is_active = 1 AND {date_col}' + (' AND j.is_us = 1' if us else '')
    counts: dict[str, int] = {}
    with connect(db_path) as conn:
        for row in conn.execute(f"SELECT j.states FROM jobs j WHERE {where}", (cutoff,)).fetchall():
            for st in json.loads(row['states'] or '[]'):
                counts[st] = counts.get(st, 0) + 1
    return sorted([{'state': k, 'n': v} for k, v in counts.items()], key=lambda x: (-x['n'], x['state']))


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    mid = len(s) // 2
    return round(s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2, 1)


def stats(db_path: Path | str | None = None) -> dict[str, Any]:
    now = _utcnow()
    cutoff_24h = _iso(now - timedelta(hours=24))
    cutoff_7d = _iso(now - timedelta(days=7))
    cutoff_30d = _iso(now - timedelta(days=30))
    cutoff_90d = _iso(now - timedelta(days=90))
    with connect(db_path) as conn:
        total_companies = conn.execute("SELECT count(*) AS n FROM companies WHERE active = 1").fetchone()['n']
        active_jobs = conn.execute("SELECT count(*) AS n FROM jobs WHERE is_active = 1").fetchone()['n']
        active_us_jobs = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1"
        ).fetchone()['n']
        active_intl_jobs = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 0"
        ).fetchone()['n']
        active_unknown_loc_jobs = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us IS NULL"
        ).fetchone()['n']
        new_last_24h = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 AND first_seen > ?", (cutoff_24h,)
        ).fetchone()['n']
        live_new_24h = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE discovered_live = 1 AND is_us = 1 AND first_seen > ?", (cutoff_24h,)
        ).fetchone()['n']
        posted_24h_us = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 "
            "AND posted_at IS NOT NULL AND posted_at > ?",
            (cutoff_24h,),
        ).fetchone()['n']
        posted_7d_us = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 "
            "AND posted_at IS NOT NULL AND posted_at > ?",
            (cutoff_7d,),
        ).fetchone()['n']
        posted_30d_us = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 "
            "AND posted_at IS NOT NULL AND posted_at > ?",
            (cutoff_30d,),
        ).fetchone()['n']
        posted_null_us = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 AND posted_at IS NULL"
        ).fetchone()['n']
        stale_90d_us = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 "
            "AND posted_at IS NOT NULL AND posted_at <= ?",
            (cutoff_90d,),
        ).fetchone()['n']
        salary_disclosed = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 AND has_salary = 1"
        ).fetchone()['n']
        desc_available = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 "
            "AND json_extract(signals, '$.description_available') = 1"
        ).fetchone()['n']
        sponsorship_offered = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 AND sponsorship_status = 'offered'"
        ).fetchone()['n']
        sponsorship_denied = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE is_active = 1 AND is_us = 1 AND sponsorship_status = 'not_offered'"
        ).fetchone()['n']
        last_updated = conn.execute(
            "SELECT max(last_successful_crawl_at) AS t FROM companies WHERE active = 1"
        ).fetchone()['t']
        ats_rows = conn.execute(
            """SELECT c.ats, count(DISTINCT c.id) AS companies,
                      SUM(CASE WHEN j.is_active = 1 AND j.is_us = 1 THEN 1 ELSE 0 END) AS us_jobs
               FROM companies c LEFT JOIN jobs j ON j.company_id = c.id
               WHERE c.active = 1 GROUP BY c.ats ORDER BY us_jobs DESC"""
        ).fetchall()
        error_companies = conn.execute(
            "SELECT count(*) AS n FROM companies WHERE active = 1 AND last_status = 'error'"
        ).fetchone()['n']

        obs_gaps = []
        posting_ages = []
        for row in conn.execute(
            "SELECT first_seen, previous_successful_crawl_at, posted_at FROM jobs "
            "WHERE discovered_live = 1 AND first_seen > ?", (cutoff_24h,)
        ).fetchall():
            fs = _parse_iso(row['first_seen'])
            prev = _parse_iso(row['previous_successful_crawl_at'])
            posted = _parse_iso(row['posted_at'])
            if fs and prev and fs >= prev:
                obs_gaps.append((fs - prev).total_seconds() / 60)
            if fs and posted and fs >= posted:
                posting_ages.append((fs - posted).total_seconds() / 60)

        med_obs = _median(obs_gaps)
        med_age = _median(posting_ages)
        return {
            'mode': 'sqlite',
            'companies': total_companies,
            'error_companies': error_companies,
            'active_jobs': active_jobs,
            'active_us_jobs': active_us_jobs,
            'active_intl_jobs': active_intl_jobs,
            'active_unknown_location_jobs': active_unknown_loc_jobs,
            'new_last_24h': live_new_24h or new_last_24h,
            'discovered_last_24h_us': live_new_24h or new_last_24h,
            'posted_last_24h_us': posted_24h_us,
            'posted_last_7d_us': posted_7d_us,
            'posted_last_30d_us': posted_30d_us,
            'posted_null_us': posted_null_us,
            'stale_over_90d_us': stale_90d_us,
            'salary_disclosed_count': salary_disclosed,
            'salary_disclosed_pct': round(100 * salary_disclosed / active_us_jobs, 1) if active_us_jobs else 0.0,
            'description_coverage_pct': round(100 * desc_available / active_us_jobs, 1) if active_us_jobs else 0.0,
            'sponsorship_offered_count': sponsorship_offered,
            'sponsorship_not_offered_count': sponsorship_denied,
            'ats_breakdown': [dict(r) for r in ats_rows],
            'last_updated_at': last_updated,
            'median_observation_gap_minutes': med_obs,
            'observation_gap_samples': len(obs_gaps),
            'median_detect_minutes': med_age,
            'median_posting_age_at_detection_minutes': med_age,
            'detection_metric_note': (
                'Posting age uses employer posted_at timestamps; discovery time reflects when JobRadar '
                'first observed the listing. On initial backfill, older listings are discovered today.'
            ),
        }


def health(db_path: Path | str | None = None) -> dict[str, Any]:
    with connect(db_path) as conn:
        conn.execute('SELECT 1').fetchone()
        count = conn.execute('SELECT count(*) AS n FROM jobs WHERE is_active = 1').fetchone()['n']
    return {'status': 'ok', 'mode': 'sqlite', 'active_jobs': count}
