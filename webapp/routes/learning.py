"""Learning page: header profiles and scoped trunk aliases (DASHBOARD_PLAN D6)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import admin_audit
import db
import directory
import learning
from webapp.deps import csrf_protect, render

router = APIRouter()


def _actor(request: Request) -> str:
    return request.session.get("user") or "operator"


def _safe_next(value, default: str = "/learning") -> str:
    text = str(value or "").strip()
    if text.startswith("/") and not text.startswith("//"):
        return text
    return default


def _context(*, conn=None, errors=None) -> dict:
    profiles = learning.list_profiles(conn=conn)
    for profile in profiles:
        mapped = {key: value for key, value in (profile.get("column_map") or {}).items()
                  if value}
        profile["map_summary"] = ", ".join(f"{key}<-{value}"
                                           for key, value in mapped.items())
    return {
        "profiles": profiles,
        "global_aliases": learning.list_global_aliases(conn=conn),
        "aliases": learning.list_aliases(conn=conn),
        "carriers": directory.list_carriers(conn=conn),
        "trunks": directory.list_trunks(conn=conn),
        "errors": errors or [],
    }


@router.get("/learning", response_class=HTMLResponse)
def learning_page(request: Request) -> HTMLResponse:
    return render(request, "learning/list.html", _context())


@router.post("/learning/profile/{profile_id}/toggle",
             dependencies=[Depends(csrf_protect)])
def toggle_profile(request: Request, profile_id: int,
                   next: str = Form("")) -> RedirectResponse:
    if not learning.set_profile_active(profile_id):
        raise HTTPException(status_code=404, detail="Profile not found")
    profile = learning.get_profile(profile_id) or {}
    admin_audit.emit("learning_profile_toggled", actor=_actor(request),
                     target_type="header_profile", target_id=profile_id,
                     active=bool(profile.get("active")))
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/learning/alias/{alias_id}/toggle",
             dependencies=[Depends(csrf_protect)])
def toggle_alias(request: Request, alias_id: int,
                 next: str = Form("")) -> RedirectResponse:
    if not learning.set_alias_active(alias_id):
        raise HTTPException(status_code=404, detail="Alias not found")
    row = learning.get_alias(alias_id) or {}
    admin_audit.emit("learning_alias_toggled", actor=_actor(request),
                     target_type="trunk_alias", target_id=alias_id,
                     active=bool(row.get("active")))
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/learning/global-alias/{alias_id}/toggle",
             dependencies=[Depends(csrf_protect)])
def toggle_global_alias(request: Request, alias_id: int,
                        next: str = Form("")) -> RedirectResponse:
    if not learning.set_global_alias_active(alias_id):
        raise HTTPException(status_code=404, detail="Global alias not found")
    row = learning.get_global_alias(alias_id) or {}
    admin_audit.emit("learning_global_alias_toggled", actor=_actor(request),
                     target_type="global_column_alias", target_id=alias_id,
                     active=bool(row.get("active")), target=row.get("target"))
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/learning/global-alias/{alias_id}/keep",
             dependencies=[Depends(csrf_protect)])
def keep_global_alias(request: Request, alias_id: int,
                      next: str = Form("")) -> RedirectResponse:
    user = _actor(request)
    if not learning.mark_global_alias_reviewed(alias_id, actor=user):
        raise HTTPException(status_code=404, detail="Global alias not found")
    admin_audit.emit("learning_global_alias_kept", actor=user,
                     target_type="global_column_alias", target_id=alias_id)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/learning/profile/{profile_id}/keep",
             dependencies=[Depends(csrf_protect)])
def keep_profile(request: Request, profile_id: int,
                 next: str = Form("")) -> RedirectResponse:
    user = _actor(request)
    if not learning.mark_profile_reviewed(profile_id, actor=user):
        raise HTTPException(status_code=404, detail="Profile not found")
    admin_audit.emit("learning_profile_kept", actor=user,
                     target_type="header_profile", target_id=profile_id)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/learning/alias/{alias_id}/keep",
             dependencies=[Depends(csrf_protect)])
def keep_alias(request: Request, alias_id: int,
               next: str = Form("")) -> RedirectResponse:
    user = _actor(request)
    if not learning.mark_alias_reviewed(alias_id, actor=user):
        raise HTTPException(status_code=404, detail="Alias not found")
    admin_audit.emit("learning_alias_kept", actor=user, target_type="trunk_alias",
                     target_id=alias_id)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/learning/aliases", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect)])
def create_alias(request: Request, alias: str = Form(""), trunk_id: str = Form(""),
                 carrier_id: str = Form(""),
                 sender_domain: str = Form("")) -> HTMLResponse:
    user = request.session.get("user") or "operator"
    conn = db.connect()
    try:
        errors: list[str] = []
        if not str(alias or "").strip():
            errors.append("Alias text is required.")
        chosen_trunk = (directory.get_trunk(int(trunk_id), conn=conn)
                        if str(trunk_id).isdigit() else None)
        if chosen_trunk is None:
            errors.append("Choose a trunk.")
        carrier_value = int(carrier_id) if str(carrier_id).isdigit() else None
        domain_value = str(sender_domain or "").strip() or None
        if carrier_value is None and not domain_value:
            errors.append(
                "An alias must be scoped to a carrier or a sender domain (never global).")
        if carrier_value is not None:
            row = conn.execute("SELECT 1 FROM carriers WHERE id=?",
                               (carrier_value,)).fetchone()
            if row is None:
                errors.append("Choose a valid carrier.")
        if errors:
            context = _context(conn=conn, errors=errors)
        else:
            alias_id = learning.save_alias(
                alias=alias, trunk_id=int(chosen_trunk["id"]),
                carrier_id=carrier_value, sender_domain=domain_value,
                confirmed_by=user, conn=conn)
            row = learning.get_alias(alias_id) or {}
            admin_audit.emit("learning_alias_created", actor=user,
                             target_type="trunk_alias", target_id=alias_id,
                             alias=row.get("alias"), carrier_id=carrier_value,
                             sender_domain=domain_value,
                             trunk_id=int(chosen_trunk["id"]))
            context = None
    finally:
        conn.close()
    if context is not None:
        return render(request, "learning/list.html", context, status_code=400)
    return RedirectResponse("/learning", status_code=303)
