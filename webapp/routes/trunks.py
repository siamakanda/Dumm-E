"""Trunks screen + sync command enqueue."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import commands
import directory
from webapp.deps import csrf_protect, latest_sync, render

router = APIRouter()


@router.get("/trunks", response_class=HTMLResponse)
def trunks_page(request: Request) -> HTMLResponse:
    return render(request, "trunks/list.html", {
        "trunks": directory.list_trunks(),
        "latest_sync": latest_sync(),
    })


@router.post("/trunks/sync", dependencies=[Depends(csrf_protect)])
def sync_now(request: Request) -> RedirectResponse:
    commands.enqueue("sync_trunks",
                     requested_by=request.session.get("user") or "operator")
    return RedirectResponse("/trunks", status_code=303)
