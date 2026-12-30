import csv
import hashlib
import io
import json
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path

import redis.asyncio as aioredis
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, HttpUrl
from starlette.concurrency import run_in_threadpool

from app import config, sqlite_store
from app.categories import CATEGORIES, PATTERNS, annotate
from app.db import connect
from app.hunt import APPLICATION_ID_SQL, APPLIED_SQL, SIMILAR_SQL, canonical_url, name_key, pay_filter, workspace

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).parent / "static"
EVALS_FILE = ROOT / "evals" / "latest_results.json"

_REFRESH_LOCK = threading.Lock()
_LAST_REFRESH = 0.0
_REFRESH_RUNNING = False
REFRESH_COOLDOWN_SEC = int(os.getenv("REFRESH_COOLDOWN_SEC", "300"))
LIVE_POLL_MINUTES = int(os.getenv("LIVE_POLL_MINUTES", "0"))


def _csv_cell(value):
    """Neutralize spreadsheet formula injection in exported CSV cells."""
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _run_background_refresh():
    global _REFRESH_RUNNING, _LAST_REFRESH
    from app.crawl_snapshot import crawl_all
    try:
        crawl_all(db_path=sqlite_store.default_sqlite_path())
    except Exception as exc:
        print(f"background refresh error: {type(exc).__name__}: {exc}", flush=True)
    finally:
        with _REFRESH_LOCK:
            _REFRESH_RUNNING = False
            _LAST_REFRESH = time.monotonic()


def _live_poller_loop(stop_event: threading.Event):
    interval_sec = max(60, LIVE_POLL_MINUTES * 60)
    while not stop_event.is_set():
        with _REFRESH_LOCK:
            already = _REFRESH_RUNNING
            if not already:
                globals()["_REFRESH_RUNNING"] = True
        if not already:
            _run_background_refresh()
        stop_event.wait(interval_sec)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    stop_event = threading.Event()
    if sqlite_store.use_sqlite() and LIVE_POLL_MINUTES > 0:
        t = threading.Thread(target=_live_poller_loop, args=(stop_event,), daemon=True)
        t.start()
    yield
    stop_event.set()


app = FastAPI(title="JobRadar", version="2.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def mark_origin(request: Request, call_next):
    head = request.method == "HEAD"
    if head and request.url.path != "/jobs/stream":
        request.scope["method"] = "GET"
    response = await call_next(request)
    if head:
        async def empty():
            if False:
                yield b""
        response.body_iterator = empty()
    private_paths = {"/applications", "/applications/export", "/workspaces"}
    if request.headers.get("authorization") or request.url.path in private_paths:
        response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-JobRadar-Origin"] = "api"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


LEVELS = {
    "newgrad": r"(new\s*grad|entry[\s-]*level|early[\s-]*career|graduate|university|campus|junior"
               r"|\massociate\M|\m(i|1)\M\s*$|engineer\s+(i|1)\M|analyst\s+(i|1)\M|developer\s+(i|1)\M)",
    "intern": r"\m(intern|internship|co-?op)\M",
}
SENIOR = r"\m(senior|sr\.?|staff|principal|lead|manager|director|head|vp|architect)\M"

JOB_COLS = """
j.id, c.name AS company, c.ats, j.title, j.location, j.states, j.remote, j.is_us,
j.url, j.posted_at, j.first_seen, j.discovered_live, j.signals,
j.signals->'requirements' AS requirements, j.signals->'salary' AS salary,
j.signals->'sponsorship' AS sponsorship, j.signals->'opt' AS opt,
j.signals->'entry_level' AS entry_level, j.signals->'start_dates' AS start_dates,
j.reactivated_at, j.reactivation_count,
coalesce((SELECT jsonb_agg(candidate) FROM (SELECT old.id,old.url,old.first_seen FROM jobs old
    WHERE old.company_id=j.company_id AND old.title=j.title AND coalesce(old.location,'')=coalesce(j.location,'')
      AND NOT old.is_active AND old.first_seen<j.first_seen ORDER BY old.first_seen DESC LIMIT 5) candidate),
      '[]'::jsonb) AS possible_repost_of, NULL::boolean AS applied, NULL::bigint AS application_id,
NULL::boolean AS previously_applied_similar,
coalesce((SELECT jsonb_agg(jsonb_build_object('fiscal_year', h.fiscal_year, 'filings_count', h.filings_count,
    'record_type',h.record_type,'source_url',h.source_url,'employer_name',h.employer_name))
    FROM sponsor_history h WHERE h.company_id=c.id), '[]'::jsonb) AS sponsor_history
"""

VALID_SORTS = {
    "newest_discovered": "j.first_seen DESC, j.id DESC",
    "newest_posted": "j.posted_at DESC NULLS LAST, j.id DESC",
    "highest_pay": (
        "(SELECT max((s->>'max')::numeric) "
        "FROM jsonb_array_elements(coalesce(j.signals->'salary'->'ranges','[]'::jsonb)) s "
        "WHERE lower(s->>'interval') IN ('year','annual','annually','annum','1 year','yearly','yr','yrs') "
        "AND upper(s->>'currency')='USD' AND jsonb_typeof(s->'max')='number') DESC NULLS LAST, "
        "j.posted_at DESC NULLS LAST, j.id DESC"
    ),
}


def _filters(q, location, state, us, remote, level, hours, category="", company="", date_field="discovered"):
    from app.categories import CATEGORY_EXCLUDES, DEPT_EXCLUDES
    if date_field == "posted":
        where = ["j.is_active", "j.posted_at IS NOT NULL", "j.posted_at > now() - %(hours)s::int * interval '1 hour'"]
    else:
        where = ["j.is_active", "j.first_seen > now() - %(hours)s::int * interval '1 hour'"]
    args = {"hours": hours}
    if q:
        where.append("(j.title ILIKE %(q)s OR c.name ILIKE %(q)s)")
        args["q"] = f"%{q}%"
    if company:
        where.append("c.name ILIKE %(company)s")
        args["company"] = f"%{company}%"
    if location:
        where.append("j.location ILIKE %(loc)s")
        args["loc"] = f"%{location}%"
    if state:
        where.append("j.states && %(states)s")
        args["states"] = [s.strip().upper() for s in state.split(",") if s.strip()]
    if us:
        where.append("j.is_us")
    if remote:
        where.append("j.remote")
    if level == "entry_body":
        where.append("j.signals->'entry_level'->>'status'='entry_evidence' AND j.title !~* %(senior)s")
        args["senior"] = SENIOR
    if level in LEVELS:
        where.append("j.title ~* %(lvl)s AND j.title !~* %(senior)s")
        args |= {"lvl": LEVELS[level], "senior": SENIOR}
    if category:
        if category not in PATTERNS:
            raise HTTPException(status_code=422, detail="Unknown job category")
        where.append("j.title ~* %(category_pattern)s")
        args["category_pattern"] = PATTERNS[category]
        if category in CATEGORY_EXCLUDES:
            where.append("j.title !~* %(category_exclude)s")
            args["category_exclude"] = CATEGORY_EXCLUDES[category]
        if category in DEPT_EXCLUDES:
            where.append("coalesce(j.signals->>'department','') !~* %(dept_exclude)s")
            args["dept_exclude"] = DEPT_EXCLUDES[category]
    return " AND ".join(where), args


def _load_evals():
    if EVALS_FILE.exists():
        try:
            return json.loads(EVALS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    return None


def _query_jobs(*, q="", location="", state="", us=True, remote=False,
                level="", hours=24, date_field="discovered", limit=50,
                before_id=None, before_seen=None, category="", company="",
                sponsorship="", opt_mentioned=False, salary_disclosed=False,
                requirement="", applied="all", min_comp=None, comp_interval="year",
                comp_currency="USD", keep_unknown_pay=False,
                sponsor_history_only=False, reactivated_only=False,
                available_from=None, sort="newest_discovered", authorization=None):
    if sort not in VALID_SORTS:
        raise HTTPException(422, "sort must be newest_discovered, newest_posted, or highest_pay")
    if date_field not in {"discovered", "posted"}:
        raise HTTPException(422, "date_field must be discovered or posted")
    if sqlite_store.use_sqlite():
        return sqlite_store.list_jobs_with_total(
            q=q, location=location, state=state, us=us, remote=remote, level=level,
            hours=hours, date_field=date_field, limit=limit, before_id=before_id, before_seen=before_seen,
            category=category, company=company, sponsorship=sponsorship,
            opt_mentioned=opt_mentioned, salary_disclosed=salary_disclosed,
            requirement=requirement, applied=applied, min_comp=min_comp,
            comp_interval=comp_interval, comp_currency=comp_currency,
            keep_unknown_pay=keep_unknown_pay, sponsor_history_only=sponsor_history_only,
            reactivated_only=reactivated_only, available_from=available_from,
            sort=sort, authorization=authorization,
        )
    workspace_id = workspace(authorization, required=applied != "all")
    if applied not in {"all", "exclude", "only"}:
        raise HTTPException(422, "applied must be all, exclude or only")
    # Requirement filters surface evidence, never assert personal eligibility.
    base_where, args = _filters(q, location, state, us, remote, level, hours, category, company, date_field=date_field)
    args["workspace_id"] = workspace_id
    if applied != "all":
        base_where += " AND " + (APPLIED_SQL if applied == "only" else f"NOT ({APPLIED_SQL})")
    if min_comp is not None:
        clause, pay_args = pay_filter(min_comp, comp_interval, comp_currency, keep_unknown_pay)
        base_where += " AND " + clause
        args.update(pay_args)
    if sponsor_history_only:
        base_where += " AND EXISTS (SELECT 1 FROM sponsor_history h WHERE h.company_id=c.id AND h.filings_count>0)"
    if available_from:
        base_where += """ AND (jsonb_array_length(coalesce(j.signals->'start_dates','[]'::jsonb))=0 OR EXISTS (
            SELECT 1 FROM jsonb_array_elements(j.signals->'start_dates') d
            WHERE (d->>'date')::date >= %(available_from)s::date
              OR (d->>'precision'='month' AND date_trunc('month',(d->>'date')::date)
                  >= date_trunc('month',%(available_from)s::date))))"""
        args["available_from"] = available_from
    if reactivated_only:
        base_where += " AND j.reactivation_count>0"
    if requirement:
        if requirement not in {"experience", "doctoral_degree", "work_authorization",
                               "enrollment", "graduation_window"}:
            raise HTTPException(status_code=422, detail="Unknown requirement type")
        base_where += " AND j.signals->'requirements'->'findings' @> %(requirement)s::jsonb"
        args["requirement"] = json.dumps([{"type": requirement}])
    if sponsorship:
        if sponsorship not in {"offered", "not_offered", "unknown", "conflicting", "exclude_denied"}:
            raise HTTPException(status_code=422, detail="Unknown sponsorship status")
        if sponsorship == "exclude_denied":
            base_where += " AND coalesce(j.signals->'sponsorship'->>'status', 'unknown') <> 'not_offered'"
        else:
            base_where += " AND coalesce(j.signals->'sponsorship'->>'status', 'unknown') = %(sponsorship)s"
            args["sponsorship"] = sponsorship
    if opt_mentioned:
        base_where += " AND j.signals->'opt'->>'mentioned' = 'true'"
    if salary_disclosed:
        base_where += " AND jsonb_array_length(coalesce(j.signals->'salary'->'ranges', '[]'::jsonb)) > 0"
    page_where = base_where
    page_args = dict(args)
    if sort == "newest_discovered" and before_seen is not None and before_id is not None:
        page_where += " AND (j.first_seen, j.id) < (%(before_seen)s, %(before_id)s)"
        page_args["before_seen"] = before_seen
        page_args["before_id"] = before_id
    elif before_id:
        page_where += " AND j.id < %(before_id)s"
        page_args["before_id"] = before_id
    columns = JOB_COLS
    if workspace_id:
        columns = columns.replace("NULL::boolean AS applied", f"{APPLIED_SQL} AS applied").replace(
            "NULL::bigint AS application_id", f"{APPLICATION_ID_SQL} AS application_id").replace(
            "NULL::boolean AS previously_applied_similar", f"{SIMILAR_SQL} AS previously_applied_similar")
    sql = f"""
    SELECT {columns} FROM jobs j JOIN companies c ON c.id = j.company_id
    WHERE {page_where} ORDER BY {VALID_SORTS[sort]} LIMIT %(limit)s
    """
    count_sql = f"SELECT count(*) AS n FROM jobs j JOIN companies c ON c.id = j.company_id WHERE {base_where}"
    with connect() as conn:
        total = conn.execute(count_sql, args).fetchone()["n"]
        rows = annotate(conn.execute(sql, {**page_args, "limit": limit}).fetchall())
    return rows, total


@app.get("/jobs")
def list_jobs(response: Response,
              q: str = "", location: str = "", state: str = "", us: bool = True, remote: bool = False,
              level: str = "", hours: int = Query(24, le=24 * 365), date_field: str = "discovered",
              limit: int = Query(50, le=200),
              before_id: int | None = None, before_seen: datetime | None = None,
              category: str = "", company: str = "",
              sponsorship: str = "", opt_mentioned: bool = False, salary_disclosed: bool = False,
              requirement: str = "", applied: str = "all",
              min_comp: float | None = Query(None, ge=0, allow_inf_nan=False), comp_interval: str = "year",
              comp_currency: str = Query("USD", min_length=3, max_length=3), keep_unknown_pay: bool = False,
              sponsor_history_only: bool = False, reactivated_only: bool = False,
              available_from: date | None = None,
              sort: str = "newest_discovered",
              authorization: str | None = Header(None)):
    rows, total = _query_jobs(
        q=q, location=location, state=state, us=us, remote=remote, level=level,
        hours=hours, date_field=date_field, limit=limit, before_id=before_id, before_seen=before_seen,
        category=category, company=company, sponsorship=sponsorship,
        opt_mentioned=opt_mentioned, salary_disclosed=salary_disclosed,
        requirement=requirement, applied=applied, min_comp=min_comp,
        comp_interval=comp_interval, comp_currency=comp_currency,
        keep_unknown_pay=keep_unknown_pay, sponsor_history_only=sponsor_history_only,
        reactivated_only=reactivated_only, available_from=available_from,
        sort=sort, authorization=authorization,
    )
    response.headers["X-Total-Count"] = str(total)
    response.headers["Access-Control-Expose-Headers"] = "X-Total-Count"
    return rows


@app.get("/jobs/export")
def export_jobs(q: str = "", location: str = "", state: str = "", us: bool = True, remote: bool = False,
                level: str = "", hours: int = Query(168, le=24 * 365), date_field: str = "discovered",
                category: str = "", company: str = "",
                sponsorship: str = "", opt_mentioned: bool = False, salary_disclosed: bool = False,
                requirement: str = "", applied: str = "all",
                min_comp: float | None = Query(None, ge=0, allow_inf_nan=False), comp_interval: str = "year",
                comp_currency: str = Query("USD", min_length=3, max_length=3), keep_unknown_pay: bool = False,
                sponsor_history_only: bool = False, reactivated_only: bool = False,
                available_from: date | None = None, sort: str = "newest_discovered",
                authorization: str | None = Header(None)):
    rows, _ = _query_jobs(
        q=q, location=location, state=state, us=us, remote=remote, level=level, hours=hours,
        date_field=date_field, limit=200, category=category, company=company, sponsorship=sponsorship,
        opt_mentioned=opt_mentioned, salary_disclosed=salary_disclosed, requirement=requirement,
        applied=applied, min_comp=min_comp, comp_interval=comp_interval,
        comp_currency=comp_currency, keep_unknown_pay=keep_unknown_pay,
        sponsor_history_only=sponsor_history_only, reactivated_only=reactivated_only,
        available_from=available_from, sort=sort, authorization=authorization,
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Company", "Title", "Location", "Remote", "States", "ATS", "Categories",
        "Salary", "Sponsorship", "OPT Mentioned", "Entry Evidence",
        "First Seen", "Posted At", "Direct Apply URL",
    ])
    for j in rows:
        ranges = (j.get("salary") or {}).get("ranges") or []
        pay = "; ".join(
            f"{r.get('currency') or '$'} {r.get('min')}-{r.get('max')} / {r.get('interval') or 'unspecified'}"
            for r in ranges
        )
        writer.writerow([
            _csv_cell(j.get("company")), _csv_cell(j.get("title")), _csv_cell(j.get("location")),
            "yes" if j.get("remote") else "no", ",".join(j.get("states") or []),
            _csv_cell(j.get("ats")), ",".join(j.get("categories") or []),
            _csv_cell(pay), _csv_cell((j.get("sponsorship") or {}).get("status", "unknown")),
            "yes" if (j.get("opt") or {}).get("mentioned") else "no",
            _csv_cell((j.get("entry_level") or {}).get("status", "unknown")),
            _csv_cell(j.get("first_seen")), _csv_cell(j.get("posted_at")), _csv_cell(j.get("url")),
        ])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="jobradar-jobs.csv"'},
    )


@app.get("/jobs/stream")
async def stream(request: Request):
    """Server sent events: one event per job published to jobs:new after the client connects."""
    if sqlite_store.use_sqlite():
        return JSONResponse(
            {"detail": "SSE stream unavailable in standalone SQLite mode; use polling"},
            status_code=503,
        )

    async def gen():
        r = aioredis.from_url(config.REDIS_URL, decode_responses=True, socket_timeout=30)
        last = "$"
        try:
            while not await request.is_disconnected():
                resp = await r.xread({config.NEW_JOBS_STREAM: last}, block=15000, count=100)
                if not resp:
                    yield ": ping\n\n"
                    continue
                msgs = resp[0][1]
                last = msgs[-1][0]
                ids = [int(m["job_id"]) for _, m in msgs]
                for row in await run_in_threadpool(_jobs_by_id, ids):
                    yield f"data: {json.dumps(row, default=str)}\n\n"
        finally:
            await r.aclose()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/jobs/{job_id}")
def job_detail(job_id: int, authorization: str | None = Header(None)):
    if sqlite_store.use_sqlite():
        return sqlite_store.get_job(job_id, authorization=authorization)
    workspace_id = workspace(authorization, required=False)
    columns = JOB_COLS
    args = {"job_id": job_id, "workspace_id": workspace_id}
    if workspace_id:
        columns = columns.replace("NULL::boolean AS applied", f"{APPLIED_SQL} AS applied").replace(
            "NULL::bigint AS application_id", f"{APPLICATION_ID_SQL} AS application_id").replace(
            "NULL::boolean AS previously_applied_similar", f"{SIMILAR_SQL} AS previously_applied_similar")
    with connect() as conn:
        row = conn.execute(
            f"SELECT {columns} FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.id = %(job_id)s",
            args,
        ).fetchone()
    if not row:
        raise HTTPException(404, "Job not found")
    return annotate([row])[0]


class ApplicationInput(BaseModel):
    company: str = Field(min_length=1, max_length=300)
    title: str = Field(min_length=1, max_length=500)
    url: HttpUrl
    applied_at: datetime | None = None


@app.post("/workspaces", status_code=201)
def create_workspace():
    if sqlite_store.use_sqlite():
        return sqlite_store.create_workspace()
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    with connect() as conn:
        row = conn.execute("INSERT INTO workspaces(token_hash) VALUES (%s) RETURNING id", (digest,)).fetchone()
    return {"workspace_id": row["id"], "token": token}


@app.post("/applications")
def sync_applications(items: ApplicationInput | list[ApplicationInput], authorization: str | None = Header(None)):
    items = [items] if isinstance(items, ApplicationInput) else items
    if not 1 <= len(items) <= 1000:
        raise HTTPException(422, "Send 1 to 1000 applications per batch")
    if sqlite_store.use_sqlite():
        return sqlite_store.sync_applications(items, authorization)
    wid = workspace(authorization, required=True)
    ids = []
    with connect() as conn:
        for item in items:
            row = conn.execute("""INSERT INTO applications
                (workspace_id,company,title,url,canonical_url,company_key,title_key,applied_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,coalesce(%s,now()))
                ON CONFLICT (workspace_id,canonical_url) DO UPDATE SET company=EXCLUDED.company,
                  title=EXCLUDED.title,company_key=EXCLUDED.company_key,title_key=EXCLUDED.title_key
                RETURNING id""", (wid, item.company, item.title, str(item.url), canonical_url(item.url),
                                  name_key(item.company), name_key(item.title), item.applied_at)).fetchone()
            ids.append(row["id"])
    return {"synced": len(ids), "application_ids": ids}


@app.get("/applications")
def applications(limit: int = Query(1000, ge=1, le=1000), before_id: int | None = None,
                 authorization: str | None = Header(None)):
    if sqlite_store.use_sqlite():
        return sqlite_store.list_applications(limit, before_id, authorization)
    wid = workspace(authorization, required=True)
    with connect() as conn:
        return conn.execute("SELECT id,company,title,url,applied_at FROM applications "
                            "WHERE workspace_id=%s AND (%s::bigint IS NULL OR id<%s) ORDER BY id DESC LIMIT %s",
                            (wid, before_id, before_id, limit)).fetchall()


@app.get("/applications/export")
def export_applications(authorization: str | None = Header(None)):
    rows = applications(limit=1000, before_id=None, authorization=authorization)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Company", "Title", "URL", "Applied At"])
    for r in rows:
        writer.writerow([r["id"], _csv_cell(r["company"]), _csv_cell(r["title"]),
                         _csv_cell(r["url"]), _csv_cell(r["applied_at"])])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="jobradar-applications.csv"'},
    )


@app.delete("/applications/{application_id}")
def remove_application(application_id: int, authorization: str | None = Header(None)):
    if sqlite_store.use_sqlite():
        return sqlite_store.delete_application(application_id, authorization)
    wid = workspace(authorization, required=True)
    with connect() as conn:
        row = conn.execute("DELETE FROM applications WHERE id=%s AND workspace_id=%s RETURNING id",
                           (application_id, wid)).fetchone()
    if not row:
        raise HTTPException(404, "Application not found")
    return {"removed": row["id"]}


def _jobs_by_id(ids):
    with connect() as conn:
        return annotate(conn.execute(f"SELECT {JOB_COLS} FROM jobs j JOIN companies c ON c.id = j.company_id "
                                     "WHERE j.id = ANY(%s)", (ids,)).fetchall())


@app.get("/companies")
def companies(q: str = "", limit: int = Query(30, ge=1, le=100)):
    if sqlite_store.use_sqlite():
        return sqlite_store.companies(q, limit)
    with connect() as conn:
        return conn.execute(
            "SELECT DISTINCT name FROM companies WHERE active AND name ILIKE %s "
            "ORDER BY name LIMIT %s", (f"%{q}%", limit)
        ).fetchall()


@app.get("/coverage")
def coverage(company: str = Query(..., min_length=1, max_length=200)):
    if sqlite_store.use_sqlite():
        return sqlite_store.coverage(company)
    with connect() as conn:
        rows = conn.execute(
            "SELECT c.id, c.name, c.ats, c.last_status, c.last_crawled_at, "
            "count(j.id) FILTER (WHERE j.is_active) AS active_jobs "
            "FROM companies c LEFT JOIN jobs j ON j.company_id=c.id "
            "WHERE c.active AND c.name ILIKE %s GROUP BY c.id ORDER BY c.name LIMIT 30",
            (f"%{company.strip()}%",)
        ).fetchall()
    return {"covered": bool(rows), "companies": rows}


@app.get("/categories")
def categories():
    return [{"id": key, "label": label} for key, (label, _) in CATEGORIES.items()]


@app.get("/states")
def states(hours: int = Query(24 * 7, le=24 * 365), us: bool = True, date_field: str = "discovered"):
    if date_field not in {"discovered", "posted"}:
        raise HTTPException(422, "date_field must be discovered or posted")
    if sqlite_store.use_sqlite():
        return sqlite_store.states(hours=hours, us=us, date_field=date_field)
    us_clause = "AND j.is_us" if us else ""
    date_clause = (
        "j.posted_at IS NOT NULL AND j.posted_at > now() - %s::int * interval '1 hour'"
        if date_field == "posted"
        else "j.first_seen > now() - %s::int * interval '1 hour'"
    )
    sql = f"""
    SELECT s AS state, count(*) AS n FROM jobs j, unnest(j.states) s
    WHERE j.is_active {us_clause} AND {date_clause}
    GROUP BY 1 ORDER BY 2 DESC
    """
    with connect() as conn:
        return conn.execute(sql, (hours,)).fetchall()


@app.get("/health")
def health():
    if sqlite_store.use_sqlite():
        return sqlite_store.health()
    with connect() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok", "mode": "postgres"}


@app.get("/evals")
def evals():
    data = _load_evals()
    if not data:
        raise HTTPException(404, "Eval benchmark results not generated yet")
    return data


@app.post("/refresh", status_code=202)
def refresh():
    global _REFRESH_RUNNING
    if not sqlite_store.use_sqlite():
        return {"status": "scheduled", "message": "Postgres workers refresh boards automatically every few minutes."}
    if os.getenv("VERCEL"):
        return JSONResponse(
            {
                "status": "readonly",
                "message": "Serverless snapshots refresh automatically via scheduled GitHub Actions sync.",
            },
            status_code=200,
        )
    with _REFRESH_LOCK:
        if _REFRESH_RUNNING:
            return {"status": "running", "message": "A live refresh is already in progress."}
        elapsed = time.monotonic() - _LAST_REFRESH
        if _LAST_REFRESH > 0 and elapsed < REFRESH_COOLDOWN_SEC:
            wait = int(REFRESH_COOLDOWN_SEC - elapsed)
            return JSONResponse(
                {"status": "cooldown", "message": f"Boards were just refreshed. Try again in {wait}s."},
                status_code=429,
            )
        _REFRESH_RUNNING = True
    threading.Thread(target=_run_background_refresh, daemon=True).start()
    return {"status": "started", "message": "Live ATS refresh started in the background."}


@app.get("/stats")
def stats():
    eval_data = _load_evals()
    eval_summary = (eval_data or {}).get("metrics")
    if sqlite_store.use_sqlite():
        result = sqlite_store.stats()
        result["eval_metrics"] = eval_summary
        return result
    sql = """
    SELECT
      (SELECT count(*) FROM companies WHERE active) AS companies,
      (SELECT count(*) FROM companies WHERE active AND last_status='error') AS error_companies,
      (SELECT count(*) FROM jobs WHERE is_active) AS active_jobs,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us) AS active_us_jobs,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us = false) AS active_intl_jobs,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us IS NULL) AS active_unknown_location_jobs,
      (SELECT count(*) FROM jobs WHERE discovered_live AND is_us
         AND first_seen > now() - interval '24 hours') AS new_last_24h,
      (SELECT count(*) FROM jobs WHERE discovered_live AND is_us
         AND first_seen > now() - interval '24 hours') AS discovered_last_24h_us,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us
         AND posted_at IS NOT NULL AND posted_at > now() - interval '24 hours') AS posted_last_24h_us,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us
         AND posted_at IS NOT NULL AND posted_at > now() - interval '7 days') AS posted_last_7d_us,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us
         AND posted_at IS NOT NULL AND posted_at > now() - interval '30 days') AS posted_last_30d_us,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us AND posted_at IS NULL) AS posted_null_us,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us
         AND posted_at IS NOT NULL AND posted_at <= now() - interval '90 days') AS stale_over_90d_us,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us
         AND jsonb_array_length(coalesce(signals->'salary'->'ranges','[]'::jsonb))>0) AS salary_disclosed_count,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us
         AND signals->>'description_available'='true') AS description_available_count,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us
         AND signals->'sponsorship'->>'status'='offered') AS sponsorship_offered_count,
      (SELECT count(*) FROM jobs WHERE is_active AND is_us
         AND signals->'sponsorship'->>'status'='not_offered') AS sponsorship_not_offered_count,
      (SELECT max(last_successful_crawl_at) FROM companies WHERE active) AS last_updated_at,
      (SELECT percentile_cont(0.5) WITHIN GROUP
         (ORDER BY extract(epoch FROM first_seen - previous_successful_crawl_at) / 60)
       FROM jobs WHERE discovered_live AND previous_successful_crawl_at IS NOT NULL
         AND first_seen > now() - interval '24 hours') AS median_observation_gap_minutes,
      (SELECT count(*) FROM jobs WHERE discovered_live AND previous_successful_crawl_at IS NOT NULL
         AND first_seen > now() - interval '24 hours') AS observation_gap_samples,
      (SELECT percentile_cont(0.5) WITHIN GROUP
         (ORDER BY extract(epoch FROM first_seen - posted_at) / 60)
       FROM jobs WHERE discovered_live AND posted_at IS NOT NULL) AS median_detect_minutes
    """
    with connect() as conn:
        result = conn.execute(sql).fetchone()
        ats_rows = conn.execute(
            "SELECT c.ats, count(DISTINCT c.id) AS companies, "
            "count(j.id) FILTER (WHERE j.is_active AND j.is_us) AS us_jobs "
            "FROM companies c LEFT JOIN jobs j ON j.company_id=c.id "
            "WHERE c.active GROUP BY c.ats ORDER BY us_jobs DESC"
        ).fetchall()
    us_total = result["active_us_jobs"] or 0
    desc_total = result.pop("description_available_count", 0) or 0
    sal_total = result["salary_disclosed_count"] or 0
    result["mode"] = "postgres"
    result["salary_disclosed_pct"] = round(100 * sal_total / us_total, 1) if us_total else 0.0
    result["description_coverage_pct"] = round(100 * desc_total / us_total, 1) if us_total else 0.0
    result["ats_breakdown"] = ats_rows
    result["eval_metrics"] = eval_summary
    result["median_posting_age_at_detection_minutes"] = result["median_detect_minutes"]
    result["detection_metric_note"] = (
        "Posting age includes upstream publication delays; observation gap is an upper bound "
        "since the preceding successful full feed crawl. Historical jobs have no observation bound.")
    return result


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
