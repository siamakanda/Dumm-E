"""Local dashboard for the folder-first engine (bound to 127.0.0.1).

No login - it is a localhost-only tool. CSRF protection is kept (an open page can still be cross-site
POSTed to localhost, and a push is a real portal write).

Actions run in a **background thread** and return a job id immediately, so the page never sits on a
blocking load. The dashboard polls ``/jobs/<id>`` and streams the engine's log lines into a live console
overlay; when the job ends it reloads and shows the resulting success/info/warning/error banner.
"""
from __future__ import annotations

import datetime as dt
import hmac
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import config
import engine
from store import Store
from upload import commit_allowed

log = logging.getLogger("dummy.engine_web")
TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

FAVICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0" stop-color="#6366f1"/><stop offset="0.55" stop-color="#4f46e5"/>'
    '<stop offset="1" stop-color="#4338ca"/></linearGradient></defs>'
    '<rect width="64" height="64" rx="16" fill="url(#g)"/>'
    '<g fill="none" stroke="#ffffff" stroke-width="5" stroke-linecap="round">'
    '<path d="M18 23h28"/><path d="M18 32h18"/><path d="M18 41h12"/></g></svg>'
)


def _read_audit(limit: int = 200) -> list[dict]:
    """Newest-first audit records from data/audit.jsonl (read-only)."""
    entries: list[dict] = []
    try:
        if config.AUDIT_LOG.exists():
            lines = config.AUDIT_LOG.read_text(encoding="utf-8").splitlines()[-limit:]
            for line in reversed(lines):
                try:
                    entries.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        pass
    return entries


def _read_job_log(path: Path, limit: int = 8) -> list[dict]:
    """Newest-first persisted job records (data/jobs.jsonl)."""
    entries: list[dict] = []
    try:
        if path.exists():
            lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
            for line in reversed(lines):
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                when = entry.get("finished")
                if when:
                    entry["when"] = dt.datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M:%S")
                entry["last_line"] = (entry.get("lines") or [""])[-1]
                entries.append(entry)
    except Exception:
        pass
    return entries


def _mtime_label(path: Path) -> str:
    try:
        return dt.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _mtime_ago(path: Path) -> str:
    """Human "x ago" label for a file's mtime (empty when the file is missing)."""
    try:
        then = dt.datetime.fromtimestamp(path.stat().st_mtime)
    except Exception:
        return ""
    secs = (dt.datetime.now() - then).total_seconds()
    if secs < 0:
        return "just now"
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def _job_status_reason(job: dict) -> str:
    """Return a short operator-facing explanation for a blocked or incomplete job."""
    status = (job.get("status") or "").lower()
    reasons = {
        "needs_mapping": "No reliable mapping for this deck. Use Fix with AI or add header aliases before converting.",
        "needs_date": "Set a valid effective date before upload.",
        "validation_error": "Converted rows failed validation. Review the issues before trying again.",
        "failed": "The action failed. Review the job log and fix the root cause before retrying.",
        "unmapped": "This deck has not been mapped to a trunk yet.",
        "mapped": "The deck is mapped and ready for conversion.",
        "dry_run": "The deck has converted cleanly and is ready for review.",
        "uploaded": "The deck is uploaded on the switch; assign it to the trunk when ready.",
        "assigned": "This deck is already assigned to a switch trunk.",
    }
    return reasons.get(status, "")


def _filter_jobs(jobs: list[dict], *, q: str = "", st: str = "", car: str = "") -> list[dict]:
    """Search / status / carrier filters applied to the whole job list (not just one page)."""
    kept: list[dict] = []
    for job in jobs:
        status = job.get("status") or ""
        if st == "__problems":
            if status not in PROBLEM_STATUSES:
                continue
        elif st and status != st:
            continue
        if car and (job.get("carrier_name") or "").lower() != car:
            continue
        if q:
            haystack = " ".join(str(job.get(key) or "") for key in
                                ("file_name", "status", "trunk_label", "carrier_name")).lower()
            if q not in haystack:
                continue
        kept.append(job)
    return kept


def _flag_job(job: dict) -> dict:
    """Attach staleness flags used by the dashboard (dates are never acted on here)."""
    job["stale_date"] = False
    ed = job.get("effective_date")
    if ed:
        try:
            job["stale_date"] = dt.date.fromisoformat(str(ed)[:10]) < dt.date.today()
        except Exception:
            job["stale_date"] = False
    job["scheduled_overdue"] = False
    scheduled = job.get("scheduled_at_utc")
    if scheduled:
        try:
            when = dt.datetime.fromisoformat(str(scheduled).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=dt.timezone.utc)
            job["scheduled_overdue"] = (job.get("status") == "uploaded"
                                        and when < dt.datetime.now(dt.timezone.utc))
        except Exception:
            job["scheduled_overdue"] = False
    job["status_reason"] = _job_status_reason(job)
    return job


class _BufferHandler(logging.Handler):
    """Collects log lines from the running job into its console buffer."""

    def __init__(self, lines, lock):
        super().__init__()
        self._lines = lines
        self._lock = lock
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record):
        try:
            text = self.format(record)
        except Exception:                                  # never let logging break a job
            text = record.getMessage()
        with self._lock:
            self._lines.append(text)


_job_ctx = threading.local()      # job record currently running on this worker thread

PROBLEM_STATUSES = frozenset({"failed", "validation_error", "needs_mapping", "needs_date"})

SORT_COLUMNS = {                  # ?sort= value -> deck_jobs column
    "job_id": "job_id",
    "file": "file_name",
    "status": "status",
    "date": "effective_date",
    "rows": "rows",
}
NUMERIC_SORTS = frozenset({"job_id", "rows"})


class _JobManager:
    """Tiny in-memory job + flash store for a single-user local dashboard."""

    def __init__(self, timeout: float = 300.0, log_path=None):
        self._lock = threading.Lock()
        self._jobs: dict[int, dict] = {}
        self._counter = 0
        self._flashes: list[dict] = []
        self._write_lock = threading.Lock()          # one switch write at a time
        self.timeout = timeout                       # seconds before a job is marked timed-out
        self._log_path = Path(log_path) if log_path else None

    def _persist(self, job: dict) -> None:
        """Append a finished job to the on-disk activity log (best effort)."""
        if not self._log_path:
            return
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "id": job["id"], "kind": job["kind"], "status": job["status"],
                "started": job.get("started"), "finished": job.get("finished"),
                "elapsed": round((job.get("finished") or time.time()) - job["started"], 1),
                "lines": list(job["lines"])[-40:],
                "flashes": list(job.get("flashes") or []),
            }
            with self._log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except Exception:
            log.exception("could not persist job log")

    def start(self, kind: str, action, *, write: bool = False) -> int:
        with self._lock:
            self._counter += 1
            job_id = self._counter
            job = {"id": job_id, "kind": kind, "status": "running", "lines": [],
                   "flashes": [], "started": time.time()}
            self._jobs[job_id] = job
            finished = [i for i, j in self._jobs.items() if j["status"] != "running"]
            for old in finished[:-20]:                     # keep memory bounded
                self._jobs.pop(old, None)

        def run():
            _job_ctx.job = job
            if write and not self._write_lock.acquire(blocking=False):
                with self._lock:
                    job["lines"].append("skipped: another switch action is already running")
                self.flash("warning", "Busy",
                           "Another switch action is running - wait for it to finish, then retry.")
                job["status"] = "done"
                job["finished"] = time.time()
                self._persist(job)
                _job_ctx.job = None
                return
            timer = None
            if self.timeout and self.timeout > 0:
                timer = threading.Timer(self.timeout, self._expire, args=(job,))
                timer.daemon = True
                timer.start()
            handler = _BufferHandler(job["lines"], self._lock)
            logger = logging.getLogger("dummy")
            logger.addHandler(handler)
            with self._lock:
                job["lines"].append(f"$ {kind}")
            try:
                action()
                job["status"] = "done"
            except BaseException as exc:
                log.exception("job %s failed", job_id)
                with self._lock:
                    job["lines"].append(f"ERROR: {exc}")
                self.flash("error", "Something went wrong",
                           "The action could not be completed. Please try again.")
                job["status"] = "error"
            finally:
                if timer:
                    timer.cancel()
                logger.removeHandler(handler)
                job["finished"] = time.time()
                if write:
                    self._write_lock.release()
                self._persist(job)
                _job_ctx.job = None

        threading.Thread(target=run, daemon=True, name=f"dummy-job-{job_id}").start()
        return job_id

    def _expire(self, job: dict) -> None:
        with self._lock:
            if job["status"] != "running":
                return
            job["lines"].append(f"ERROR: timed out after {self.timeout:.0f}s")
            job["status"] = "error"
            job["finished"] = time.time()
        _job_ctx.job = job                       # runs on the timer thread, so set it here
        try:
            self.flash("warning", "Timed out",
                       "The action took too long and was stopped in the dashboard. "
                       "Check the switch before retrying.")
        finally:
            _job_ctx.job = None

    def get(self, job_id: int) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {"id": job["id"], "kind": job["kind"], "status": job["status"],
                    "lines": list(job["lines"]), "flashes": list(job.get("flashes") or []),
                    "elapsed": round((job.get("finished") or time.time()) - job["started"], 1)}

    def flash(self, kind: str, title: str, message: str = "") -> None:
        """Queue a banner. Inside a job it belongs to that job, so two tabs never steal it."""
        item = {"kind": kind, "title": title, "message": message}
        job = getattr(_job_ctx, "job", None)
        with self._lock:
            if job is not None:
                job.setdefault("flashes", []).append(item)
            else:
                self._flashes.append(item)

    def pop_flashes(self) -> list[dict]:
        with self._lock:
            items = self._flashes
            self._flashes = []
            return items


def create_app(*, db_path=None, secret=None, enable_scheduler: bool = True) -> FastAPI:
    db_path = str(db_path or config.DB_PATH)
    secret_key = secret or config.SESSION_SECRET or "dev-insecure-change-me"

    app = FastAPI(title="Dummy engine", docs_url=None, redoc_url=None)
    app.add_middleware(SessionMiddleware, secret_key=secret_key, session_cookie="dummy_engine",
                       same_site="lax")
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    job_log_path = Path(db_path).parent / "jobs.jsonl"
    jobs = _JobManager(timeout=float(os.getenv("DUMMY_JOB_TIMEOUT", "300")),
                       log_path=job_log_path)
    try:
        reconcile_seconds = max(0.0, float(os.getenv("DUMMY_RECONCILE_MINUTES", "10") or 0)) * 60
    except ValueError:
        reconcile_seconds = 600.0

    # ---- session helpers -------------------------------------------------
    def csrf_token(request: Request) -> str:
        token = request.session.get("csrf")
        if not token:
            token = secrets.token_urlsafe(24)
            request.session["csrf"] = token
        return token

    def csrf_ok(request: Request, form) -> bool:
        expected = request.session.get("csrf") or ""
        return bool(expected) and hmac.compare_digest(str(form.get("_csrf") or ""), expected)

    def render(request: Request, name: str, **context):
        return templates.TemplateResponse(
            request=request, name=name,
            context={"request": request, "csrf": csrf_token(request), **context})

    # ---- routes ----------------------------------------------------------
    @app.get("/favicon.svg", include_in_schema=False)
    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return Response(content=FAVICON, media_type="image/svg+xml")

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        flashes = jobs.pop_flashes()
        store = Store.open(db_path)
        try:
            all_jobs = store.list_jobs()
            stats = {"total": len(all_jobs)}
            for job in all_jobs:
                stats[job["status"]] = stats.get(job["status"], 0) + 1
                trunk = store.get_trunk(job["trunk_id"]) if job["trunk_id"] else None
                job["trunk_label"] = trunk["trunk_name"] if trunk else ""
                job["carrier_name"] = trunk.get("carrier_name", "") if trunk else ""
                job["can_write"] = bool(trunk) and commit_allowed(store, trunk)[0]
                _flag_job(job)
            trunks = store.all_trunks()
            counts = store.trunk_job_counts()
            approved = {t["trunk_id"]: store.is_approved(t["trunk_id"]) for t in trunks}
            last = {t["trunk_id"]: store.last_deck(t["trunk_id"]) for t in trunks}
        finally:
            store.close()
        carriers = sorted({t.get("carrier_name", "") for t in trunks if t.get("carrier_name")})
        trunks_csv = config.DATA_DIR / "trunks.csv"
        host = request.url.hostname or "127.0.0.1"
        port = request.url.port or int(os.getenv("DUMMY_PORT", "8090"))

        # filters are authoritative on the server so they span the whole dataset, not one page
        q = str(request.query_params.get("q") or "").strip().lower()
        st = str(request.query_params.get("st") or "").strip()
        car = str(request.query_params.get("car") or "").strip().lower()
        filtered = _filter_jobs(all_jobs, q=q, st=st, car=car)

        sort = str(request.query_params.get("sort") or "job_id").strip()
        if sort not in SORT_COLUMNS:
            sort = "job_id"
        direction = str(request.query_params.get("dir") or "").strip().lower()
        if direction not in ("asc", "desc"):
            direction = "desc"
        column = SORT_COLUMNS[sort]

        def sort_key(job: dict):
            value = job.get(column)
            if sort in NUMERIC_SORTS:
                return (value is None, float(value or 0))
            return (value is None, str(value or "").lower())

        filtered.sort(key=sort_key, reverse=(direction == "desc"))

        # server-side pagination for large job tables (small tables render on one page)
        try:
            page_size = int(request.query_params.get("size", "100"))
        except (TypeError, ValueError):
            page_size = 100
        page_size = max(20, min(500, page_size))
        try:
            page = int(request.query_params.get("page", "1"))
        except (TypeError, ValueError):
            page = 1
        total_jobs = len(all_jobs)
        filtered_total = len(filtered)
        pages = max(1, (filtered_total + page_size - 1) // page_size)
        page = max(1, min(page, pages))
        start = (page - 1) * page_size
        page_jobs = filtered[start:start + page_size]
        page_sizes = sorted({25, 50, 100, 200, page_size})
        query = {key: value for key, value in
                 (("q", q), ("st", st), ("car", car)) if value}
        query["size"] = page_size
        filter_qs = urlencode(query)

        return render(request, "engine.html", jobs=page_jobs, trunks=trunks, stats=stats,
                      flashes=flashes, counts=counts, approved=approved, last=last,
                      audit=_read_audit(60), last_synced=_mtime_label(trunks_csv),
                      synced_ago=_mtime_ago(trunks_csv), carriers=carriers,
                      env_label=f"LOCAL ENGINE \u00b7 {host}:{port}",
                      portal_ready=bool(trunks) and bool(_mtime_label(trunks_csv)),
                      total_jobs=total_jobs, has_any_jobs=bool(all_jobs),
                      filtered_total=filtered_total, q=q, st=st, car=car, filter_qs=filter_qs,
                      sort=sort, dir=direction, page_sizes=page_sizes,
                      job_timeout=jobs.timeout,
                      page=page, pages=pages, page_size=page_size,
                      showing_from=(start + 1 if filtered_total else 0),
                      showing_to=min(start + page_size, filtered_total),
                      job_runs=_read_job_log(job_log_path, 8))

    @app.get("/jobs/{job_id}")
    async def job_status(job_id: int):
        job = jobs.get(job_id)
        if job is None:
            return PlainTextResponse("unknown job", status_code=404)
        return job

    @app.get("/jobs/{job_id}/converted")
    async def converted_deck(job_id: int):
        """Serve the converted deck for human review before an upload (read-only)."""
        store = Store.open(db_path)
        try:
            job = store.get_job(job_id)
        finally:
            store.close()
        if not job or not job.get("converted_path"):
            return PlainTextResponse("no converted deck for this job", status_code=404)
        path = Path(str(job["converted_path"]))
        if not path.is_file():
            return PlainTextResponse("converted deck is not on disk", status_code=404)
        data = path.read_text(encoding="utf-8", errors="replace")
        name = (Path(job.get("file_name") or path.name).stem or "deck") + "_converted.csv"
        return Response(content=data, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'inline; filename="{name}"'})

    @app.post("/inbox/upload")
    async def inbox_upload(request: Request):
        """Save dropped deck files into inbox/ then scan them (dry, local-only)."""
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)
        allowed = {".csv", ".xlsx", ".zip"}
        received: list[tuple[str, bytes]] = []
        for item in form.getlist("files"):
            filename = getattr(item, "filename", None)
            if not filename:
                continue
            name = Path(filename).name.strip()
            if Path(name).suffix.lower() not in allowed:
                log.warning("inbox upload: ignoring unsupported file %r", name)
                continue
            received.append((name, await item.read()))
        if not received:
            return PlainTextResponse("no supported files (use .csv, .xlsx or .zip)",
                                     status_code=400)

        def work():
            inbox = Path(config.INBOX_DIR)
            inbox.mkdir(parents=True, exist_ok=True)
            saved = 0
            for name, blob in received:
                (inbox / name).write_bytes(blob)
                saved += 1
                log.info("inbox upload: saved %s (%d bytes)", name, len(blob))
            store = Store.open(db_path)
            try:
                scanned, created = engine.scan_inbox(store)
            finally:
                store.close()
            if created:
                jobs.flash("success", "Files received",
                           f"{saved} file(s) saved to the inbox; {created} new deck(s) added.")
            else:
                jobs.flash("info", "No new decks",
                           f"{saved} file(s) saved, but nothing new was added.")

        return {"job": jobs.start("Receive files", work)}


    @app.post("/map/{job_id}")
    async def map_job(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                raw = str(form.get("trunk_id") or "").strip()
                job = store.get_job(job_id)
                if not job or not raw.isdigit():
                    jobs.flash("warning", "No trunk selected",
                               "Choose a trunk from the list before saving.")
                    return
                trunk_id = int(raw)
                trunk = store.get_trunk(trunk_id)
                if not trunk:
                    jobs.flash("warning", "Unknown trunk",
                               "That trunk is not in the list any more - sync trunks and try again.")
                    return
                store.set_job_mapping(job_id, trunk_id)
                jobs.flash("success", "Mapping saved",
                           f"{job['file_name']} is now mapped to {trunk['trunk_name']}.")
            finally:
                store.close()

        return {"job": jobs.start("Save mapping", work)}

    @app.post("/run")
    async def run_all(request: Request):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                results = engine.run_mapped(store)
            finally:
                store.close()
            if not results:
                jobs.flash("info", "Nothing to convert",
                           "Map at least one deck to a trunk, then convert again.")
                return
            ready = sum(1 for item in results if item.get("status") == "dry_run")
            issues = len(results) - ready
            if issues:
                jobs.flash("warning", "Converted with issues",
                           f"{ready} deck(s) are ready to review; {issues} need attention - "
                           "see the status column.")
            else:
                jobs.flash("success", "Conversion complete",
                           f"{ready} deck(s) converted to our template and ready to review.")

        return {"job": jobs.start("Convert mapped decks", work)}

    @app.post("/run/{job_id}")
    async def run_one(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                results = engine.run_mapped(store, job_id)
            finally:
                store.close()
            first = (results or [{}])[0]
            status = first.get("status")
            if status == "dry_run":
                jobs.flash("success", "Deck converted",
                           "The deck is ready to review. Push it when you're satisfied.")
            elif status == "validation_error":
                jobs.flash("warning", "Deck needs attention",
                           "It didn't pass validation - open the status details before pushing.")
            elif status == "needs_mapping":
                jobs.flash("warning", "Unknown layout",
                           "Some columns couldn't be mapped. Set the trunk's header aliases, "
                           "then convert again.")
            else:
                jobs.flash("info", "Nothing to convert", "Map this deck to a trunk first.")

        return {"job": jobs.start("Convert deck", work)}

    @app.post("/scan")
    async def scan_inbox(request: Request):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                scanned, created = engine.scan_inbox(store)
            finally:
                store.close()
            if created:
                jobs.flash("success", "Scan complete",
                           f"{scanned} file(s) scanned, {created} new deck(s) added to the inbox.")
            else:
                jobs.flash("info", "No new decks",
                           f"{scanned} file(s) scanned - nothing new to add.")

        return {"job": jobs.start("Scan inbox", work)}

    @app.post("/sync")
    async def sync_trunks(request: Request):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            from types import SimpleNamespace
            store = Store.open(db_path)
            report: dict = {}
            try:
                engine.cmd_sync(store, SimpleNamespace(headed=False), report)
            finally:
                store.close()
            if report.get("unassigned"):
                jobs.flash("warning", "Trunks synced - decks changed on the switch",
                           f"{len(report['unassigned'])} deck(s) are no longer assigned to their trunk; "
                           "those rows are back to 'Uploaded' so you can assign them again.")
            else:
                jobs.flash("success", "Trunks synced", "Trunk list refreshed from the switch.")

        return {"job": jobs.start("Sync trunks", work, write=True)}

    @app.post("/trunks/approve/{trunk_id}")
    async def approve_trunk_by_id(request: Request, trunk_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                trunk = store.get_trunk(trunk_id)
                if not trunk:
                    jobs.flash("info", "No such trunk", "Refresh the trunk list and try again.")
                    return
                store.approve(trunk_id, by="dashboard", carrier_id=trunk.get("carrier_id"))
                jobs.flash("success", "Trunk approved",
                           f"{trunk['trunk_name']} may now receive uploaded decks.")
            finally:
                store.close()

        return {"job": jobs.start("Approve trunk", work)}

    @app.post("/upload/{job_id}")
    async def upload_job_route(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            # Own the SQLite connection inside this worker thread: Playwright's sync API needs a
            # thread with no running event loop, and sqlite3 connections are thread-affine.
            store = Store.open(db_path)
            try:
                job = store.get_job(job_id)
                if not job or not job["trunk_id"]:
                    jobs.flash("info", "Nothing to upload", "Convert a mapped deck first.")
                    return
                from portal import Portal
                with Portal(headless=True) as portal:
                    results = engine.upload_jobs(store, portal, commit=True, job_id=job_id)
                item = (results or [{}])[0]
                status = item.get("status")
                if status == "uploaded":
                    jobs.flash("success", "Deck uploaded",
                               f"{item.get('deck_name', 'The deck')} was created and its rates uploaded "
                               f"(deck {item.get('deck_id')}). Assign it to the trunk next.")
                elif status == "skipped":
                    jobs.flash("info", "Nothing to upload",
                               item.get("reason") or "This deck is already uploaded.")
                elif status == "refused":
                    jobs.flash("warning", "Upload blocked",
                               item.get("reason") or "This trunk isn't approved.")
                else:
                    jobs.flash("error", "Upload failed",
                               item.get("error") or "The deck could not be uploaded.")
            finally:
                store.close()

        return {"job": jobs.start("Upload to deck", work, write=True)}

    @app.post("/assign/{job_id}")
    async def assign_job_route(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                job = store.get_job(job_id)
                if not job or not job.get("deck_id"):
                    jobs.flash("info", "Nothing to assign",
                               "Upload the deck to the switch first.")
                    return
                allowed, _ = commit_allowed(store, store.get_trunk(int(job["trunk_id"])))
                if not allowed:
                    jobs.flash("warning", "Assign blocked",
                               "This trunk isn't approved for automatic writes.")
                    return
                from portal import Portal
                with Portal(headless=True) as portal:
                    results = engine.assign_jobs(store, portal, commit=True, job_id=job_id)
                item = (results or [{}])[0]
                if item.get("status") == "assigned":
                    jobs.flash("success", "Deck assigned",
                               f"{item.get('deck_name', 'The deck')} is now the rate deck on the trunk.")
                elif item.get("status") == "skipped":
                    jobs.flash("info", "Nothing to assign", item.get("reason") or "Already assigned.")
                elif item.get("status") == "refused":
                    jobs.flash("warning", "Assign blocked",
                               item.get("reason") or "This trunk isn't approved for automatic writes.")
                else:
                    jobs.flash("error", "Assign failed",
                               item.get("error") or "The deck could not be assigned. It is still uploaded.")
            finally:
                store.close()

        return {"job": jobs.start("Assign to trunk", work, write=True)}

    @app.post("/schedule/{job_id}")
    async def schedule_route(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                result = engine.schedule_activation(
                    store, job_id, str(form.get("scheduled_at_utc") or ""))
            finally:
                store.close()
            if result.get("status") == "scheduled":
                when = result.get("scheduled_at_utc") or "manual"
                jobs.flash("success", "Activation scheduled",
                           f"Deck will activate at {when} (UTC).")
            else:
                jobs.flash("warning", "Could not schedule",
                           result.get("reason") or result.get("error") or "")

        return {"job": jobs.start("Schedule activation", work)}

    @app.post("/approve/{job_id}")
    async def approve_trunk_route(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                job = store.get_job(job_id)
                trunk = store.get_trunk(int(job["trunk_id"])) if job and job.get("trunk_id") else None
                if not trunk:
                    jobs.flash("info", "Nothing to approve", "Map the deck to a trunk first.")
                    return
                store.approve(int(trunk["trunk_id"]), by="dashboard",
                              carrier_id=trunk.get("carrier_id"))
                jobs.flash("success", "Trunk approved",
                           f"{trunk['trunk_name']} may now receive uploaded decks. Assign when ready.")
            finally:
                store.close()

        return {"job": jobs.start("Approve trunk", work)}

    @app.post("/apply-mapping/{job_id}")
    async def apply_mapping_route(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                result = engine.apply_suggestion(store, job_id)
            finally:
                store.close()
            status = result.get("status")
            if status == "dry_run":
                jobs.flash("success", "Mapping applied",
                           "Saved the suggested columns for this trunk and converted the deck - "
                           "review it, then upload.")
            elif status == "needs_mapping":
                jobs.flash("warning", "Still incomplete",
                           "The suggestion didn't cover every column - set the remaining aliases.")
            elif status == "validation_error":
                jobs.flash("warning", "Deck needs attention",
                           "The mapping applied but the deck didn't pass validation.")
            else:
                jobs.flash("info", "Nothing to apply",
                           result.get("error") or "No suggested mapping for this deck.")

        return {"job": jobs.start("Apply suggested mapping", work)}

    @app.post("/verify/{job_id}")
    async def verify_deck_route(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                job = store.get_job(job_id)
                if not job or not job.get("deck_id"):
                    jobs.flash("info", "Nothing to verify", "Upload the deck first.")
                    return
                from portal import Portal
                with Portal(headless=True) as portal:
                    result = engine.verify_deck(store, portal, job)
            finally:
                store.close()
            status = result.get("status")
            if status == "found_unassigned":
                live = result.get("trunk_deck_id")
                now_uses = f"deck {live}" if live else "no deck"
                jobs.flash("warning", "Deck no longer assigned",
                           f"Deck {result['deck_id']} is still on the switch, but its trunk now uses "
                           f"{now_uses}. The row is back to 'Uploaded' so you can assign it again.")
            elif status == "found" and result.get("name_matches"):
                jobs.flash("success", "Deck confirmed",
                           f"Deck {result['deck_id']} '{result['name']}' exists on the switch.")
            elif status == "found":
                jobs.flash("warning", "Deck name differs",
                           f"Recorded '{result['expected']}', but the switch shows '{result['name']}'.")
            elif status == "missing":
                jobs.flash("warning", "Deck not found",
                           f"Deck {result['deck_id']} is not on the switch anymore (was it deleted?).")
            else:
                jobs.flash("error", "Verify failed",
                           result.get("error") or "Could not read the switch.")

        return {"job": jobs.start("Verify deck", work, write=True)}

    @app.post("/date/{job_id}")
    async def set_date_route(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                result = engine.apply_date(store, job_id, str(form.get("effective_date") or ""))
            finally:
                store.close()
            status = result.get("status")
            if status == "dry_run":
                jobs.flash("success", "Date set",
                           f"{result.get('deck_name', 'Deck')} - review it, then upload.")
            elif status == "needs_date":
                jobs.flash("warning", "Date still needed",
                           "Enter a valid effective date (YYYY-MM-DD).")
            elif status == "needs_mapping":
                jobs.flash("warning", "Mapping needed",
                           "The date is set, but some columns are still unmapped.")
            elif status == "validation_error":
                jobs.flash("warning", "Deck needs attention",
                           "The date is set but the deck didn't pass validation.")
            else:
                jobs.flash("error", "Could not set date",
                           result.get("error") or "Use a valid YYYY-MM-DD date.")

        return {"job": jobs.start("Set effective date", work)}

    @app.post("/redo/{job_id}")
    async def redo_route(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                job = store.get_job(job_id)
                if not job or not job.get("deck_id"):
                    jobs.flash("info", "Nothing to redo", "This deck isn't uploaded yet.")
                    return
                from portal import Portal
                with Portal(headless=True) as portal:
                    result = engine.redo_upload(store, portal, job)
            finally:
                store.close()
            status = result.get("status")
            if status in ("dry_run", "mapped", "needs_date"):
                jobs.flash("success", "Deck removed",
                           f"Deck {result.get('deleted')} was deleted. Set the date (if needed) "
                           "and upload again.")
            elif status == "refused":
                jobs.flash("warning", "Cannot redo",
                           result.get("reason") or "The deck is assigned to a trunk.")
            else:
                jobs.flash("error", "Redo failed",
                           result.get("error") or "Could not delete the deck.")

        return {"job": jobs.start("Redo upload", work, write=True)}

    @app.post("/fix-ai/{job_id}")
    async def fix_ai_route(request: Request, job_id: int):
        form = await request.form()
        if not csrf_ok(request, form):
            return PlainTextResponse("bad csrf", status_code=403)

        def work():
            store = Store.open(db_path)
            try:
                result = engine.fix_with_ai(store, job_id)
            finally:
                store.close()
            status = result.get("status")
            if status == "dry_run":
                jobs.flash("success", "AI mapping applied",
                           f"Mapped in {result.get('steps', 1)} step(s) and converted "
                           f"{result.get('rows', 0)} rows - review it, then upload.")
            elif status == "needs_human":
                jobs.flash("warning", "AI couldn't finish",
                           result.get("notes") or "Some columns still aren't mapped.")
            elif status == "needs_date":
                jobs.flash("info", "Mapped, date still needed",
                           "Set the effective date, then convert and upload.")
            elif status == "needs_mapping":
                jobs.flash("warning", "Still unmapped", "Some columns are still missing.")
            elif status == "validation_error":
                jobs.flash("warning", "Deck needs attention",
                           "The mapping applied but the deck didn't pass validation.")
            else:
                jobs.flash("error", "Fix with AI failed",
                           result.get("error") or "The agent could not run.")

        return {"job": jobs.start("Fix with AI", work)}

    @app.get("/healthz")
    async def healthz():
        try:
            store = Store(db_path)
            store.conn.execute("SELECT 1").fetchone()
            unmapped = len(store.list_jobs("unmapped"))
            store.close()
        except Exception as exc:
            return PlainTextResponse(f"unhealthy: {exc}", status_code=503)
        return {"ok": True, "unmapped": unmapped}

    def _activate_due():
        store = Store.open(db_path)
        try:
            from portal import Portal
            with Portal(headless=True) as portal:
                results = engine.activate_due(store, portal)
        finally:
            store.close()
        for item in results:
            if item.get("status") == "assigned":
                jobs.flash("success", "Deck activated",
                           f"{item.get('deck_name', '')} is now assigned to its trunk.")
            elif item.get("status") not in ("skipped",):
                jobs.flash("error", "Activation failed",
                           item.get("reason") or item.get("error") or "")

    def _reconcile():
        store = Store.open(db_path)
        try:
            from portal import Portal
            with Portal(headless=True) as portal:
                drift = engine.reconcile_assignments(store, portal)
        finally:
            store.close()
        if drift.get("unassigned"):
            jobs.flash("warning", "Deck no longer assigned",
                       f"{len(drift['unassigned'])} deck(s) were re-assigned on the switch since the last "
                       "upload - those rows are back to 'Uploaded' so you can assign them again.")

    def _scheduler_loop():
        last_reconcile = time.time()          # wait a full interval before the first check
        while not getattr(app.state, "stop_scheduler", False):
            time.sleep(60)
            if getattr(app.state, "stop_scheduler", False):
                break
            try:
                store = Store.open(db_path)
                try:
                    due = engine.due_jobs(store)
                finally:
                    store.close()
                if due:
                    jobs.start("Activate scheduled decks", _activate_due, write=True)
                if reconcile_seconds > 0 and time.time() - last_reconcile >= reconcile_seconds:
                    last_reconcile = time.time()
                    jobs.start("Reconcile assignments", _reconcile, write=True)
            except Exception:
                log.exception("scheduler pass failed")

    app.state.stop_scheduler = False
    if enable_scheduler and not os.getenv("PYTEST_CURRENT_TEST"):
        threading.Thread(target=_scheduler_loop, daemon=True, name="dummy-scheduler").start()

    return app


app = create_app()
