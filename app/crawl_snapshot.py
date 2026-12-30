"""Standalone live crawler that populates a compact SQLite snapshot from public ATS boards.

Usage:
  python -m app.crawl_snapshot --db data/jobradar.db --gzip data/vercel_db/jobradar.db.gz
"""
from __future__ import annotations

import argparse
import csv
import gzip
import shutil
import time
from pathlib import Path

import httpx

from app import sqlite_store
from app.fetchers import FETCHERS
from app.location import from_raw
from app.ratelimit import HostRateLimiter
from app.signals import enrich

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CSV = ROOT / 'data' / 'companies.csv'
USER_AGENT = 'JobRadar/0.2 (+https://github.com/chandu1512/Jobradar)'


def crawl_all(
    db_path: Path | str,
    csv_path: Path = DEFAULT_CSV,
    timeout: float = 20.0,
    min_interval: float = 0.25,
    max_companies: int | None = None,
    gzip_out: Path | None = None,
    only_new: bool = False,
) -> dict:
    """Fetch all configured companies into SQLite and optionally emit a gzipped snapshot."""
    db_path = Path(db_path)
    sqlite_store.init_db(db_path)
    limiter = HostRateLimiter(min_interval)

    with open(csv_path, newline='', encoding='utf-8') as f:
        companies = [row for row in csv.DictReader(f) if row.get('ats') in FETCHERS and row.get('slug')]
    if only_new:
        with sqlite_store.connect(db_path) as conn:
            crawled = {
                (r['ats'], r['slug'])
                for r in conn.execute(
                    "SELECT ats, slug FROM companies WHERE last_successful_crawl_at IS NOT NULL"
                ).fetchall()
            }
        companies = [c for c in companies if (c['ats'].strip(), c['slug'].strip()) not in crawled]
    if max_companies is not None:
        companies = companies[:max_companies]

    totals = {'attempted': 0, 'ok': 0, 'error': 0, 'jobs_found': 0, 'new_jobs': 0, 'errors': []}
    headers = {'User-Agent': USER_AGENT}
    with httpx.Client(timeout=timeout, headers=headers, follow_redirects=True) as client:
        for row in companies:
            name, ats, slug = row['name'].strip(), row['ats'].strip(), row['slug'].strip()
            totals['attempted'] += 1
            t0 = time.monotonic()
            with sqlite_store.connect(db_path) as conn:
                cid = sqlite_store.upsert_company(conn, name, ats, slug, source='seed')
            try:
                limiter.wait(f'{ats}.ats.local')
                jobs = FETCHERS[ats](client, slug)
                complete = getattr(jobs, 'complete', True)
                with sqlite_store._WRITE_LOCK, sqlite_store.connect(db_path) as conn:
                    found, new_count = sqlite_store.upsert_company_jobs(
                        conn, cid, list(jobs), complete=complete,
                        loc_fn=from_raw, enrich_fn=enrich, ats=ats,
                    )
                    ms = int((time.monotonic() - t0) * 1000)
                    sqlite_store.record_crawl_run(conn, cid, 'ok', found, new_count, ms)
                totals['ok'] += 1
                totals['jobs_found'] += found
                totals['new_jobs'] += new_count
                print(f'crawl {ats}/{slug}: ok found={found} new={new_count} {ms}ms', flush=True)
            except Exception as exc:
                ms = int((time.monotonic() - t0) * 1000)
                err = f'{type(exc).__name__}: {exc}'[:240]
                with sqlite_store._WRITE_LOCK, sqlite_store.connect(db_path) as conn:
                    sqlite_store.record_crawl_run(conn, cid, 'error', 0, 0, ms, err)
                totals['error'] += 1
                totals['errors'].append({'company': name, 'ats': ats, 'slug': slug, 'error': err})
                print(f'crawl {ats}/{slug}: error {err}', flush=True)

    with sqlite_store._WRITE_LOCK, sqlite_store.connect(db_path) as conn:
        sqlite_store.rebuild_fts(conn)
    import sqlite3
    with sqlite_store._WRITE_LOCK:
        vac_conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            vac_conn.execute('VACUUM')
        finally:
            vac_conn.close()

    if gzip_out is not None:
        gzip_out = Path(gzip_out)
        gzip_out.parent.mkdir(parents=True, exist_ok=True)
        tmp = gzip_out.with_suffix('.tmp')
        with open(db_path, 'rb') as f_in, gzip.open(tmp, 'wb', compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
        tmp.replace(gzip_out)
        size_mb = gzip_out.stat().st_size / (1024 * 1024)
        print(f'snapshot written: {gzip_out} ({size_mb:.2f} MB)', flush=True)

    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=sqlite_store.default_sqlite_path())
    parser.add_argument('--csv', type=Path, default=DEFAULT_CSV)
    parser.add_argument('--gzip', type=Path, dest='gzip_out', default=None)
    parser.add_argument('--max-companies', type=int, default=None)
    parser.add_argument('--timeout', type=float, default=20.0)
    parser.add_argument('--min-interval', type=float, default=0.25)
    parser.add_argument('--only-new', action='store_true')
    args = parser.parse_args()
    totals = crawl_all(
        db_path=args.db,
        csv_path=args.csv,
        timeout=args.timeout,
        min_interval=args.min_interval,
        max_companies=args.max_companies,
        gzip_out=args.gzip_out,
        only_new=args.only_new,
    )
    print(
        f"done: ok={totals['ok']}/{totals['attempted']} "
        f"jobs={totals['jobs_found']} new={totals['new_jobs']}",
        flush=True,
    )


if __name__ == '__main__':
    main()
