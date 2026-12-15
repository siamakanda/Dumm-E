"""Trunks screen + sync command enqueue."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import commands
import directory
from webapp.deps import csrf_protect, render

router = APIRouter()


def _latest_sync() -> dict | None:
    rows = [row for row in commands.list_all() if row["kind"] == "sync_trunks"]
    if not rows:
        return None
    row = dict(rows[-1])
    try:
        row["result"] = json.loads(row["result_json"]) if row.get("result_json") else None
    except ValueError:
        row["result"] = None
    return row


@router.get("/trunks", response_class=HTMLResponse)
def trunks_page(request: Request) -> HTMLResponse:
    return render(request, "trunks/list.html", {
        "trunks": directory.list_trunks(),
        "latest_sync": _latest_sync(),
    })


@router.post("/trunks/sync", dependencies=[Depends(csrf_protect)])
def sync_now(request: Request) -> RedirectResponse:
    commands.enqueue("sync_trunks",
                     requested_by=request.session.get("user") or "operator")
    return RedirectResponse("/trunks", status_code=303)
