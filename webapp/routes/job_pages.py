"""Job detail route helpers, task pages and actions."""
from __future__ import annotations

import csv
import io
import math
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, RedirectResponse, Response)

import config
import csvsafe
import db
import jobs
import preview
from cleaner import read_clean
from domain import parse_billing_cycle
from mapper import to_template
from webapp.deps import render

from webapp.routes.job_context import (
    _attachment_disposition, _context, _discard_command, _job_or_404,
    _mapping_context, _notice_text, _parse_mapping, _render_activate_page,
    _render_review, _render_rollback_page, _render_understood,
    _schedule_echo, _source_preview, _status_context, DIFF_CHANGES, DIFF_PAGE_SIZE,
    EDITABLE_STATUSES,
)

router = APIRouter()

@router.get("/jobs/{job_id}/review", response_class=HTMLResponse)
def job_review(request: Request, job_id: int) -> HTMLResponse:
    return _render_review(request, job_id,
                          notice=request.query_params.get("notice"))


@router.get("/jobs/{job_id}/activate", response_class=HTMLResponse)
def job_activate_page(request: Request, job_id: int) -> HTMLResponse:
    return _render_activate_page(request, job_id,
                                 notice=request.query_params.get("notice"))


@router.get("/jobs/{job_id}/publish")
def job_publish_redirect(request: Request, job_id: int) -> RedirectResponse:
    """Publishing is shown on the Activate step now; keep old bookmarks working."""
    return RedirectResponse(f"/jobs/{job_id}/activate", status_code=303)


@router.get("/jobs/{job_id}/upload", response_class=HTMLResponse)
def job_upload_page(request: Request, job_id: int) -> HTMLResponse:
    return _render_understood(request, job_id,
                              notice=request.query_params.get("notice"))


@router.get("/jobs/{job_id}/schedule", response_class=HTMLResponse)
def job_schedule_redirect(request: Request, job_id: int) -> HTMLResponse:
    """Backward-compatible alias: publish-stage work renders Publish, the rest Activate."""
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
    finally:
        conn.close()
    publish_stage = (job["status"] == "approved"
                     or (job["status"] == "failed"
                         and job.get("failure_stage") == "publish"))
    notice = request.query_params.get("notice")
    if publish_stage:
        return RedirectResponse(f"/jobs/{job_id}/activate", status_code=303)
    return _render_activate_page(request, job_id, notice=notice)


@router.get("/jobs/{job_id}/rollback", response_class=HTMLResponse)
def job_rollback_page(request: Request, job_id: int) -> HTMLResponse:
    return _render_rollback_page(request, job_id,
                                 notice=request.query_params.get("notice"))


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int) -> HTMLResponse:
    """Open the task on its current actionable step."""
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
    finally:
        conn.close()
    notice = request.query_params.get("notice")
    status = job["status"]
    if status in ("ready_for_review", "received"):
        return _render_review(request, job_id, notice=notice)
    if status in ("approved", "uploaded", "scheduled", "active", "rolled_back"):
        return _render_activate_page(request, job_id, notice=notice)
    if status == "failed" and job.get("failure_stage") in ("publish", "activation"):
        return _render_activate_page(request, job_id, notice=notice)
    return _render_understood(request, job_id, notice=notice)


@router.get("/jobs/{job_id}/understood", response_class=HTMLResponse)
def job_understood(request: Request, job_id: int) -> HTMLResponse:
    """Backward-compatible alias to the Upload Files step."""
    return _render_understood(request, job_id,
                              notice=request.query_params.get("notice"))


@router.get("/jobs/{job_id}/mapping", response_class=HTMLResponse)
def job_mapping(request: Request, job_id: int) -> HTMLResponse:
    return render(request, "jobs/mapping.html", _mapping_context(job_id))


@router.get("/jobs/{job_id}/delete", response_class=HTMLResponse)
def job_delete_page(request: Request, job_id: int) -> HTMLResponse:
    conn = db.connect()
    try:
        job = _job_or_404(job_id, conn)
        files = jobs.list_files(job_id, conn=conn)
        discard_pending = _discard_command(job_id, conn=conn)
    finally:
        conn.close()
    status = job["status"]
    if status in jobs.DELETABLE_STATUSES:
        action_kind = "delete"
    elif discard_pending:
        action_kind = "pending"
    elif status in jobs.DISCARDABLE_STATUSES:
        action_kind = "discard"
    else:
        action_kind = "blocked"
    return render(request, "jobs/delete.html", {
        "job": job, "files": files, "action_kind": action_kind,
        "deletable": action_kind in ("delete", "discard"),
    })


@router.get("/jobs/{job_id}/partial/mapping-preview", response_class=HTMLResponse)
def mapping_preview(request: Request, job_id: int) -> HTMLResponse:
    query = request.query_params
    column_map, transforms, errors = _parse_mapping(query)
    if errors:
        return render(request, "jobs/_mapping_preview.html",
                      {"preview_error": " ".join(errors)})
    headers, _, read_error = _source_preview(job_id)
    if read_error:
        return render(request, "jobs/_mapping_preview.html",
                      {"preview_error": read_error})
    job = jobs.get_job(job_id)
    base_cycle = str((job or {}).get("billing_cycle") or config.DEFAULT_BILLING_CYCLE)
    try:
        init, increment = parse_billing_cycle(base_cycle)
    except ValueError:
        init, increment = config.DEFAULT_INIT_DURATION, config.DEFAULT_INCREMENT
    try:
        frame = read_clean(Path(next(
            f["path"] for f in jobs.list_files(job_id) if f["role"] == "original")))
        converted = to_template(frame, {
            "column_map": column_map, "transforms": transforms,
            "default_init_duration": init, "default_increment": increment})
        rows = converted.head(5).astype("string").fillna("").values.tolist()
        columns = list(converted.columns)
    except Exception as exc:  # noqa: BLE001
        return render(request, "jobs/_mapping_preview.html",
                      {"preview_error": f"preview failed: {exc}"})
    return render(request, "jobs/_mapping_preview.html",
                  {"preview_columns": columns, "preview_rows": rows})


@router.get("/jobs/{job_id}/partial/schedule-echo", response_class=HTMLResponse)
def schedule_echo(request: Request, job_id: int) -> HTMLResponse:
    conn = db.connect()
    try:
        _job_or_404(job_id, conn)
    finally:
        conn.close()
    text, moment = _schedule_echo(request.query_params.get("activate_date", ""),
                                  request.query_params.get("activate_time", ""))
    return render(request, "jobs/_schedule_echo.html",
                  {"echo_text": text, "echo_ok": moment is not None,
                   "echo_utc": moment.strftime(config.UTC_FORMAT) if moment else None})


@router.get("/jobs/{job_id}/preview", response_class=HTMLResponse)
def job_preview(request: Request, job_id: int) -> HTMLResponse:
    context = _context(job_id, active_tab="preview")
    job = context["job"]
    files = context["files"]
    converted = [f for f in files if f["role"] == "converted"]
    file_param = request.query_params.get("file_id", "")
    selected = next((f for f in converted if str(f["id"]) == file_param), None)
    if selected is None and converted:
        selected = converted[0]
    page_raw = request.query_params.get("page", "1")
    page = int(page_raw) if page_raw.isdigit() and int(page_raw) > 0 else 1
    row_raw = request.query_params.get("row", "")
    if row_raw.isdigit() and "page" not in request.query_params:
        page = int(row_raw) // preview.DEFAULT_PAGE_SIZE + 1
    preview_data = None
    if selected and Path(selected["path"]).is_file():
        hint = job.get("converted_row_count") if len(converted) == 1 else None
        preview_data = preview.read_page(selected["path"], page=page,
                                         page_size=preview.DEFAULT_PAGE_SIZE,
                                         total_hint=hint)
        if preview_data["pages"] and page > preview_data["pages"]:
            preview_data = preview.read_page(selected["path"],
                                             page=preview_data["pages"],
                                             page_size=preview.DEFAULT_PAGE_SIZE,
                                             total_hint=hint)
    context.update({
        "converted": converted, "selected": selected, "preview": preview_data,
        "file_names": {f["id"]: (f["original_name"] or Path(f["path"]).name)
                       for f in files},
    })
    return render(request, "jobs/preview.html", context)


@router.get("/jobs/{job_id}/files", response_class=HTMLResponse)
def job_files(request: Request, job_id: int) -> HTMLResponse:
    ctx = _context(job_id, active_tab="files")
    return render(request, "jobs/files.html", ctx)


@router.get("/jobs/{job_id}/files/{file_id}")
def job_file_download(request: Request, job_id: int, file_id: int) -> Response:
    conn = db.connect()
    try:
        _job_or_404(job_id, conn)
        files = jobs.list_files(job_id, conn=conn)
    finally:
        conn.close()
    target = next((f for f in files if f["id"] == file_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="File not found")
    path = Path(target["path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File is missing on disk")
    filename = target.get("original_name") or path.name
    headers = {"Content-Disposition": _attachment_disposition(filename)}
    if path.suffix.lower() == ".csv":
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        return Response(content=csvsafe.sanitize_csv_text(text),
                        media_type="text/csv; charset=utf-8", headers=headers)
    return FileResponse(path, media_type="application/octet-stream", headers=headers)


@router.get("/jobs/{job_id}/diff", response_class=HTMLResponse)
def job_diff(request: Request, job_id: int) -> HTMLResponse:
    context = _context(job_id, active_tab="diff")
    job = context["job"]
    summary = context["diff_summary"]
    conn = db.connect()
    detail_pruned_at = None
    try:
        detail_pruned_at = jobs.get_diff_detail_pruned(job_id, conn=conn)
        change = request.query_params.get("change", "all").strip().lower()
        if change not in {key for key, _ in DIFF_CHANGES}:
            change = "all"
        q = request.query_params.get("q", "").strip()
        sort = request.query_params.get("sort", "prefix").strip().lower()
        if sort not in ("prefix", "pct"):
            sort = "prefix"
        order = request.query_params.get("order", "asc").strip().lower()
        if order not in ("asc", "desc"):
            order = "asc"
        page_raw = request.query_params.get("page", "1")
        page = int(page_raw) if page_raw.isdigit() and int(page_raw) > 0 else 1
        rows: list[dict] = []
        total = 0
        pages = 1
        unavailable = False
        delta_warning = None
        if detail_pruned_at and summary and not summary["counts"].get("unavailable"):
            # The summary is permanent; the large per-prefix table was aged out. Do not make
            # the empty table look like a failed or missing diff.
            active_count = int(summary["counts"].get("active_prefix_count") or 0)
            prefix_count = int(summary["counts"].get("prefix_count") or 0)
            if active_count > 0 and prefix_count < config.PREFIX_COUNT_FULL_WARN * active_count:
                delta_warning = {
                    "prefix_count": prefix_count,
                    "active_prefix_count": active_count,
                    "ratio": prefix_count / active_count,
                    "threshold": config.PREFIX_COUNT_FULL_WARN,
                }
        elif summary and not summary["counts"].get("unavailable"):
            rows, total = jobs.query_diff_rows(
                job_id, change=None if change == "all" else change, q=q,
                sort=sort, order=order, page=page, page_size=DIFF_PAGE_SIZE, conn=conn)
            pages = max(1, math.ceil(total / DIFF_PAGE_SIZE)) if total else 1
            counts = summary["counts"]
            active_count = int(counts.get("active_prefix_count") or 0)
            prefix_count = int(counts.get("prefix_count") or 0)
            if active_count > 0 and prefix_count < config.PREFIX_COUNT_FULL_WARN * active_count:
                delta_warning = {
                    "prefix_count": prefix_count,
                    "active_prefix_count": active_count,
                    "ratio": prefix_count / active_count,
                    "threshold": config.PREFIX_COUNT_FULL_WARN,
                }
        elif summary:
            unavailable = True
    finally:
        conn.close()

    def _url(**overrides) -> str:
        state = {"change": change, "q": q, "sort": sort, "order": order, "page": page}
        state.update(overrides)
        pairs: list[tuple[str, str]] = []
        if state.get("change") and state["change"] != "all":
            pairs.append(("change", str(state["change"])))
        if state.get("q"):
            pairs.append(("q", str(state["q"])))
        if state.get("sort"):
            pairs.append(("sort", str(state["sort"])))
        if state.get("order"):
            pairs.append(("order", str(state["order"])))
        try:
            page_value = int(state.get("page") or 1)
        except (TypeError, ValueError):
            page_value = 1
        if page_value > 1:
            pairs.append(("page", str(page_value)))
        query = urlencode(pairs)
        return f"/jobs/{job_id}/diff" + (f"?{query}" if query else "")

    prefix_order = "desc" if sort == "prefix" and order == "asc" else "asc"
    pct_order = "desc" if sort == "pct" and order == "asc" else "asc"
    chip_links = [{"key": key, "label": label,
                   "href": _url(change=key, page=1),
                   "active": key == change} for key, label in DIFF_CHANGES]
    context.update({
        "summary": summary,
        "detail_pruned_at": detail_pruned_at,
        "editable": job["status"] in EDITABLE_STATUSES,
        "notice": _notice_text(request.query_params.get("notice")),
        "unavailable": unavailable, "rows": rows, "total": total, "page": page,
        "pages": pages, "change": change, "q": q, "sort": sort, "order": order,
        "counts": summary["counts"] if summary else {},
        "avg": summary.get("avg_change_pct") if summary else None,
        "billing_terms_changed": summary.get("billing_terms_changed") if summary else 0,
        "delta_warning": delta_warning, "chip_links": chip_links,
        "prefix_href": _url(sort="prefix", order=prefix_order, page=1),
        "pct_href": _url(sort="pct", order=pct_order, page=1),
        "prev_href": _url(page=page - 1) if page > 1 else None,
        "next_href": _url(page=page + 1) if page < pages else None,
    })
    return render(request, "jobs/diff.html", context)


@router.get("/jobs/{job_id}/diff.csv")
def job_diff_csv(request: Request, job_id: int) -> Response:
    conn = db.connect()
    try:
        _job_or_404(job_id, conn)
        rows = jobs.list_diff_rows(job_id, conn=conn)
    finally:
        conn.close()
    columns = ("prefix", "change", "old_inter", "new_inter", "old_intra", "new_intra",
               "old_indet", "new_indet", "pct_inter")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([csvsafe.safe_cell(row.get(column)) for column in columns])
    return Response(
        content=out.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 _attachment_disposition(f"job-{job_id}-diff.csv")})


@router.get("/jobs/{job_id}/history", response_class=HTMLResponse)
def job_history(request: Request, job_id: int) -> HTMLResponse:
    ctx = _context(job_id, active_tab="history")
    return render(request, "jobs/history.html", ctx)


@router.get("/jobs/{job_id}/partial/status", response_class=HTMLResponse)
def job_status_partial(request: Request, job_id: int) -> HTMLResponse:
    try:
        ctx = _status_context(job_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            # A pending discard just removed the task; send the browser back to the dashboard
            # with a confirmation notice instead of an HTMX error banner.
            return Response(status_code=200,
                            headers={"HX-Redirect": "/dashboard?notice=task_discarded"})
        raise
    job = ctx["job"]
    previous_state = request.query_params.get("diff_state", "")
    page_status = request.query_params.get("page_status", "")
    was_discard_poll = request.query_params.get("discard") == "1"
    status_changed = bool(page_status and page_status != job["status"])
    diff_finished = (job["status"] == "ready_for_review" and not
                     ctx["diff_pending"] and previous_state in ("queued", "running"))
    if status_changed or diff_finished:
        ctx["oob_actions"] = True
    response = render(request, "jobs/_status.html", ctx)
    if was_discard_poll and not ctx.get("discard_pending"):
        # A pending discard finished without deleting the task (the command failed): refresh so
        # the task page shows the failure and the Discard action again.
        response.headers["HX-Refresh"] = "true"
    if status_changed or diff_finished:
        # Reload the task page so it moves to the new current step (for example received ->
        # Review Deck, or approved -> Publish) instead of leaving a stale partial behind.
        response.headers["HX-Trigger"] = '{"taskContentChanged": true}'
    return response

