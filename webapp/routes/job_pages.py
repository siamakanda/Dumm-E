"""Job detail route helpers, task pages and actions."""
from __future__ import annotations

import csv
import io
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, RedirectResponse, Response)

import config
import csvsafe
import db
import deck_ownership
import jobs
import preview
import rate_graph
from cleaner import read_clean
from domain import parse_billing_cycle
from mapper import to_template
from webapp.deps import render

from webapp.routes.job_context import (
    _affected_row_tables, _attachment_disposition, _context, _discard_command,
    _job_or_404, _mapping_context, _parse_mapping, _render_activate_page,
    _render_review, _render_rollback_page, _render_understood,
    _schedule_echo, _source_preview, _status_context,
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
    page_size = preview.parse_page_size(request.query_params.get("page_size"))
    preview_q = str(request.query_params.get("q") or "").strip()
    preview_npa = "".join(ch for ch in str(request.query_params.get("npa") or "") if ch.isdigit())
    preview_nxx = "".join(ch for ch in str(request.query_params.get("nxx") or "") if ch.isdigit())
    preview_filtered = bool(preview_q or preview_npa or preview_nxx)
    page_raw = request.query_params.get("page", "1")
    page = int(page_raw) if page_raw.isdigit() and int(page_raw) > 0 else 1
    row_raw = request.query_params.get("row", "")
    target_row = int(row_raw) if row_raw.isdigit() else None
    if target_row is not None and "page" not in request.query_params:
        page = target_row // page_size + 1
    preview_data = None
    if selected and Path(selected["path"]).is_file():
        hint = (job.get("converted_row_count")
                if len(converted) == 1 and not preview_filtered else None)
        preview_data = preview.read_page(selected["path"], page=page,
                                         page_size=page_size,
                                         total_hint=hint, q=preview_q,
                                         npa=preview_npa, nxx=preview_nxx)
        if preview_data["pages"] and page > preview_data["pages"]:
            preview_data = preview.read_page(selected["path"],
                                             page=preview_data["pages"],
                                             page_size=page_size,
                                             total_hint=hint, q=preview_q,
                                             npa=preview_npa, nxx=preview_nxx)
    target_visible = False
    if target_row is not None and preview_data:
        start = preview_data["start"]
        target_visible = start <= target_row < start + len(preview_data["rows"])
    context.update({
        "converted": converted, "selected": selected, "preview": preview_data,
        "page_size_options": preview.PAGE_SIZE_OPTIONS,
        "preview_q": preview_q,
        "preview_npa": preview_npa,
        "preview_nxx": preview_nxx,
        "preview_filtered": preview_filtered,
        "finding_tables": _affected_row_tables(context, job_id),
        "target_row": target_row,
        "target_visible": target_visible,
        "file_names": {f["id"]: (f["original_name"] or Path(f["path"]).name)
                       for f in files},
    })
    return render(request, "jobs/preview.html", context)


@router.get("/jobs/{job_id}/graph", response_class=HTMLResponse)
def job_graph(request: Request, job_id: int) -> HTMLResponse:
    context = _context(job_id, active_tab="graph")
    converted = [f for f in context["files"] if f["role"] == "converted"]
    metric = rate_graph.parse_metric(request.query_params.get("metric"))
    metric_label = rate_graph.METRIC_COLUMNS[metric][1]
    step_raw = str(request.query_params.get("step") or "auto").strip().lower()
    step_value = rate_graph.parse_step(step_raw)
    selected_step = str(step_value) if step_value is not None else "auto"
    summary = context.get("diff_summary")
    uploaded_deck_name = (context.get("uploaded_deck_name")
                          or context["job"].get("requested_deck_name")
                          or context.get("deck_name")
                          or f"New Deck #{job_id}")
    trunk_name = (context["trunk"]["name"] if context.get("trunk")
                  else context["job"].get("trunk_id") or "this trunk")
    active_deck_id = summary.get("active_deck_id") if summary else None
    active_deck_name = None
    if active_deck_id is not None:
        active_deck_name = (deck_ownership.name_for(active_deck_id)
                            or f"Current Deck #{active_deck_id}")
    comparison = None
    compare_note = None
    selected = None

    if context.get("diff_detail_pruned_at"):
        compare_note = (
            "Per-prefix diff detail aged out, so the current deck comparison is not available; "
            f"showing {uploaded_deck_name} only.")
    elif summary is None:
        if context.get("diff_pending"):
            compare_note = (
                "The rate diff is still being computed; the comparison appears after the diff "
                f"completes. Showing {uploaded_deck_name} only for now.")
        elif (context.get("diff_progress") or {}).get("state") == "failed":
            compare_note = (
                "The current deck comparison could not be computed; "
                f"showing {uploaded_deck_name} only.")
        else:
            compare_note = (
                "No current deck comparison is available yet; "
                f"showing {uploaded_deck_name} only.")
    elif active_deck_id is None:
        compare_note = (
            f"No current deck is assigned to {trunk_name} (or its rates are unavailable), so "
            "there is nothing to compare against; "
            f"showing {uploaded_deck_name} only.")
    else:
        rates = jobs.diff_rate_values(job_id, metric)
        if rates["rows"]:
            comparison = rate_graph.compare_values(
                rates["old"], rates["new"], step=step_value)
            comparison.update({
                "metric": metric, "metric_label": metric_label,
                "old_deck_id": active_deck_id,
                "active_deck_name": active_deck_name,
            })
        else:
            compare_note = (
                "The current deck comparison has no per-prefix rows; "
                f"showing {uploaded_deck_name} only.")

    if comparison is not None:
        graph = comparison
    else:
        file_param = request.query_params.get("file_id", "")
        selected = next((f for f in converted if str(f["id"]) == file_param), None)
        if selected is None and converted:
            selected = converted[0]
        if selected is not None and Path(selected["path"]).is_file():
            graph = rate_graph.compute_file(selected["path"], metric, step=step_value)
        elif selected is not None:
            graph = {"metric": metric, "metric_label": metric_label,
                     "count": 0, "invalid": 0, "buckets": [],
                     "error": "new deck file is missing on disk"}
        else:
            graph = {"metric": metric, "metric_label": metric_label,
                     "count": 0, "invalid": 0, "buckets": [],
                     "error": "no new deck is available yet"}

    buckets = graph.get("buckets", [])
    if comparison is not None:
        combo = rate_graph.combo_chart(
            buckets, total_new=int(graph.get("new", {}).get("count") or 0),
            total_old=int(graph.get("old", {}).get("count") or 0))
    else:
        combo = rate_graph.combo_chart(
            buckets, total_new=int(graph.get("count") or 0), single=True)
    context.update({
        "converted": converted, "selected": selected, "graph": graph,
        "comparison": comparison is not None, "compare_note": compare_note,
        "chart": combo,
        "uploaded_deck_name": uploaded_deck_name,
        "active_deck_name": active_deck_name,
        "metric": metric, "metric_options": [
            {"key": key, "label": label} for key, (_column, label) in
            rate_graph.METRIC_COLUMNS.items()],
        "selected_step": selected_step, "step_options": rate_graph.STEP_OPTIONS,
    })
    return render(request, "jobs/graph.html", context)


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


@router.get("/jobs/{job_id}/diff")
def job_diff(request: Request, job_id: int) -> RedirectResponse:
    """The filterable diff now lives inline on Review Deck; keep old links working."""
    return RedirectResponse(f"/jobs/{job_id}/review#review-diff", status_code=303)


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
    was_diff_pending = request.query_params.get("diff_pending") == "1"
    was_discard_poll = request.query_params.get("discard") == "1"
    status_changed = bool(page_status and page_status != job["status"])
    diff_finished = (
        job["status"] == "ready_for_review" and not ctx["diff_pending"]
        and (was_diff_pending or previous_state in ("queued", "running")))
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

