"""Review-screen rate-diff table context, coverage numbers and finding row samples."""
from __future__ import annotations

import math
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Request

import approvals
import jobs
import preview

DIFF_CHANGES = (("all", "All Results"), ("changed", "Changes Only"),
                ("new", "New"), ("removed", "Removed"),
                ("increase", "Rate Increased"), ("decrease", "Rate Decreased"),
                ("unchanged", "No Rate Change"))

REVIEW_DIFF_PAGE_SIZE = 12


def _affected_row_tables(ctx: dict, job_id: int) -> dict:
    """Read affected converted rows for finding row indexes (bounded inline table)."""
    files = ctx.get("files") or []
    converted = [f for f in files if f.get("role") == "converted"]
    by_id = {int(f["id"]): f for f in converted if f.get("id") is not None}
    fallback = converted[0] if len(converted) == 1 else None
    tables: dict = {}
    max_inline = 2000
    for finding in ctx.get("findings") or []:
        rows = finding.get("rows") or []
        if not rows:
            continue
        target = by_id.get(finding.get("file_id")) or fallback
        if not target:
            continue
        path = Path(str(target.get("path") or ""))
        if not path.is_file():
            continue
        data = preview.read_selected_rows(path, rows, limit=max_inline)
        if data["rows"]:
            tables[int(finding["id"])] = {
                "columns": data["columns"],
                "rows": data["rows"],
                "total": len(rows),
                "truncated": len(rows) > max_inline,
            }
    return tables


def _review_diff_context(request: Request, job_id: int, ctx: dict) -> None:
    """Add the compact review-screen diff table and coverage numbers."""
    summary = ctx.get("diff_summary")
    counts = (summary or {}).get("counts") or {}
    ctx["summary"] = summary
    ctx["delta_warning"] = approvals.delta_full_warning(summary)
    ctx["review_counts"] = counts
    ctx["review_unavailable"] = bool(summary and counts.get("unavailable"))
    active_count = int(counts.get("active_prefix_count") or 0)
    prefix_count = int(counts.get("prefix_count") or 0)
    ctx["coverage"] = {
        "prefix_count": prefix_count,
        "active_prefix_count": active_count,
        "difference": prefix_count - active_count,
        "pct": (100.0 * prefix_count / active_count) if active_count else None,
    }
    ctx["diff_changes"] = DIFF_CHANGES
    ctx["finding_tables"] = _affected_row_tables(ctx, job_id)
    ctx["review_has_rate_changes"] = any(
        int(counts.get(key) or 0) > 0
        for key in ("new", "removed", "increase", "decrease"))
    ctx["review_no_rate_changes"] = bool(
        summary and not counts.get("unavailable")
        and not ctx["review_has_rate_changes"]
        and int(counts.get("unchanged") or 0) > 0)
    ctx["review_change"] = "all"
    ctx["review_q"] = ""
    ctx["review_npa"] = ""
    ctx["review_nxx"] = ""
    ctx["review_rows"] = []
    ctx["review_total"] = 0
    ctx["review_page"] = 1
    ctx["review_pages"] = 1
    ctx["review_first_href"] = None
    ctx["review_prev_href"] = None
    ctx["review_next_href"] = None
    ctx["review_last_href"] = None
    ctx["review_clear_href"] = f"/jobs/{job_id}/review#review-diff"
    if not summary or counts.get("unavailable"):
        return
    q = request.query_params.get("q", "").strip()
    npa = "".join(ch for ch in str(request.query_params.get("npa") or "") if ch.isdigit())
    nxx = "".join(ch for ch in str(request.query_params.get("nxx") or "") if ch.isdigit())
    change = request.query_params.get("change", "all").strip().lower()
    allowed_changes = {key for key, _ in DIFF_CHANGES}
    if change not in allowed_changes:
        change = "all"
    raw_page = request.query_params.get("page", "1")
    page = int(raw_page) if raw_page.isdigit() and int(raw_page) > 0 else 1
    rows, total = jobs.query_diff_rows(
        job_id, change=None if change == "all" else change, q=q,
        npa=npa or None, nxx=nxx or None,
        page=page, page_size=REVIEW_DIFF_PAGE_SIZE)
    pages = max(1, math.ceil(total / REVIEW_DIFF_PAGE_SIZE)) if total else 1
    if total and page > pages:
        page = pages
        rows, total = jobs.query_diff_rows(
            job_id, change=None if change == "all" else change, q=q,
            npa=npa or None, nxx=nxx or None,
            page=page, page_size=REVIEW_DIFF_PAGE_SIZE)

    def _url(page_number: int, *, anchor: bool = True) -> str:
        pairs: list[tuple[str, str]] = []
        if change != "all":
            pairs.append(("change", change))
        if q:
            pairs.append(("q", q))
        if npa:
            pairs.append(("npa", npa))
        if nxx:
            pairs.append(("nxx", nxx))
        if page_number > 1:
            pairs.append(("page", str(page_number)))
        query = urlencode(pairs)
        target = f"/jobs/{job_id}/review" + (f"?{query}" if query else "")
        return target + ("#review-diff" if anchor else "")

    ctx.update({
        "review_change": change,
        "review_q": q,
        "review_npa": npa,
        "review_nxx": nxx,
        "review_rows": rows,
        "review_total": total,
        "review_page": page,
        "review_pages": pages,
        "review_first_href": _url(1) if page > 1 else None,
        "review_prev_href": _url(page - 1) if page > 1 else None,
        "review_next_href": _url(page + 1) if page < pages else None,
        "review_last_href": _url(pages) if page < pages else None,
        "review_clear_href": _url(1, anchor=False),
    })

