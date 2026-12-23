"""Dedicated Settings → Users pages: list, create, edit, reset, toggle and delete."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import admin_audit
import web_log
from webapp import security
from webapp.deps import csrf_protect, render

router = APIRouter()

_NOTICES = {
    "user_created": "Dashboard user created.",
    "user_updated": "Dashboard user updated.",
    "user_enabled": "Dashboard user enabled.",
    "user_disabled": "Dashboard user disabled.",
    "user_password_reset": "User password reset; their other sessions were signed out.",
    "user_deleted": "Dashboard user deleted.",
}


def _require_admin(request: Request) -> None:
    if request.session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")


def _actor(request: Request) -> str:
    return request.session.get("user") or "operator"


def _roles() -> list[tuple[str, str]]:
    return [(role, security.ROLE_LABELS.get(role, role)) for role in security.ROLES]


def _notice(request: Request) -> str | None:
    return _NOTICES.get(str(request.query_params.get("notice") or ""))


def _render_users(request: Request, *, notice: str | None = None) -> HTMLResponse:
    notice = notice or _notice(request)
    context: dict = {"users": security.list_users(), "roles": _roles()}
    if notice:
        context["notice"] = notice
    return render(request, "settings/users_list.html", context)


def _user_or_404(user_id: int) -> dict:
    target = security.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="user not found")
    return target


def _render_user_new(request: Request, *, errors: list[str] | None = None,
                     values: dict | None = None, status_code: int = 200) -> HTMLResponse:
    context = {
        "roles": _roles(),
        "user_errors": list(errors or []),
        "user_values": values or {"username": "", "display_name": "", "role": "operator"},
    }
    return render(request, "settings/user_new.html", context, status_code=status_code)


def _render_user_detail(request: Request, target: dict, *, errors: list[str] | None = None,
                        values: dict | None = None, password_errors: list[str] | None = None,
                        status_code: int = 200) -> HTMLResponse:
    context = {
        "target_user": target,
        "roles": _roles(),
        "user_errors": list(errors or []),
        "password_errors": list(password_errors or []),
        "user_values": values or {
            "username": target["username"],
            "display_name": target["display_name"],
            "role": target["role"],
        },
    }
    notice = _notice(request)
    if notice:
        context["notice"] = notice
    return render(request, "settings/user_detail.html", context, status_code=status_code)


# ---- pages -----------------------------------------------------------------

@router.get("/settings/users", response_class=HTMLResponse,
            dependencies=[Depends(_require_admin)])
def users_list(request: Request) -> HTMLResponse:
    return _render_users(request)


@router.get("/settings/users/new", response_class=HTMLResponse,
            dependencies=[Depends(_require_admin)])
def user_new_page(request: Request) -> HTMLResponse:
    return _render_user_new(request)


@router.get("/settings/users/{user_id}", response_class=HTMLResponse,
            dependencies=[Depends(_require_admin)])
def user_detail_page(request: Request, user_id: int) -> HTMLResponse:
    return _render_user_detail(request, _user_or_404(user_id))


# ---- mutations -------------------------------------------------------------

@router.post("/settings/users", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def user_create(request: Request, username: str = Form(""),
                display_name: str = Form(""), role: str = Form("operator"),
                password: str = Form(""), confirm_password: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    values = {"username": str(username or "").strip(),
              "display_name": str(display_name or "").strip(),
              "role": str(role or "operator").strip().lower()}
    errors: list[str] = []
    if password != confirm_password:
        errors.append("Passwords do not match.")
    if errors:
        return _render_user_new(request, errors=errors, values=values, status_code=400)
    try:
        created = security.create_user(
            values["username"], password, role=values["role"],
            display_name=values["display_name"])
    except Exception as exc:  # noqa: BLE001
        return _render_user_new(request, errors=[str(exc)], values=values, status_code=400)
    admin_audit.emit("user_created", actor=actor, target_type="user",
                     target_id=created["id"],
                     details={"username": created["username"], "role": created["role"]})
    web_log.emit_request("user_created", request, status=303, actor=actor,
                         user_id=created["id"], role=created["role"])
    return RedirectResponse("/settings/users?notice=user_created", status_code=303)


@router.post("/settings/users/{user_id}", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def user_update(request: Request, user_id: int, username: str = Form(""),
                display_name: str = Form(""), role: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    target = _user_or_404(user_id)
    values = {"username": str(username or "").strip(),
              "display_name": str(display_name or "").strip(),
              "role": str(role or "").strip().lower()}
    try:
        updated = security.update_user(
            user_id, username=values["username"], display_name=values["display_name"],
            role=values["role"])
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        return _render_user_detail(request, target, errors=[str(exc)], values=values,
                                   status_code=400)
    admin_audit.emit("user_updated", actor=actor, target_type="user", target_id=user_id,
                     details={"username": updated["username"], "role": updated["role"]})
    web_log.emit_request("user_updated", request, status=303, actor=actor,
                         user_id=user_id, role=updated["role"])
    return RedirectResponse(f"/settings/users/{user_id}?notice=user_updated", status_code=303)


@router.post("/settings/users/{user_id}/toggle", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def user_toggle(request: Request, user_id: int) -> HTMLResponse:
    actor = _actor(request)
    target = _user_or_404(user_id)
    try:
        updated = security.toggle_user(
            user_id, current_user_id=request.session.get("user_id"))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        return _render_user_detail(request, target, errors=[str(exc)], status_code=400)
    notice = "user_enabled" if updated["active"] else "user_disabled"
    admin_audit.emit("user_toggled", actor=actor, target_type="user", target_id=user_id,
                     details={"username": updated["username"], "active": updated["active"]})
    web_log.emit_request("user_toggled", request, status=303, actor=actor,
                         user_id=user_id, active=updated["active"])
    return RedirectResponse(f"/settings/users/{user_id}?notice={notice}", status_code=303)


@router.post("/settings/users/{user_id}/password", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def user_password_reset(request: Request, user_id: int,
                        new_password: str = Form(""),
                        confirm_password: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    target = _user_or_404(user_id)
    try:
        updated = security.reset_user_password(
            user_id, new_password, confirm_password)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        return _render_user_detail(request, target, password_errors=[str(exc)],
                                   status_code=400)
    admin_audit.emit("user_password_reset", actor=actor, target_type="user",
                     target_id=user_id, details={"username": updated["username"]})
    web_log.emit_request("user_password_reset", request, status=303, actor=actor,
                         user_id=user_id)
    return RedirectResponse(f"/settings/users/{user_id}?notice=user_password_reset",
                            status_code=303)


@router.post("/settings/users/{user_id}/delete", response_class=HTMLResponse,
             dependencies=[Depends(csrf_protect), Depends(_require_admin)])
def user_delete(request: Request, user_id: int, confirm: str = Form("")) -> HTMLResponse:
    actor = _actor(request)
    target = _user_or_404(user_id)
    if str(confirm or "").strip().lower() not in ("1", "on", "true", "yes"):
        return _render_user_detail(
            request, target,
            errors=["Confirm user deletion before removing it."], status_code=400)
    try:
        removed = security.delete_user(
            user_id, current_user_id=request.session.get("user_id"))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        return _render_user_detail(request, target, errors=[str(exc)], status_code=400)
    admin_audit.emit("user_deleted", actor=actor, target_type="user", target_id=user_id,
                     details={"username": removed["username"], "role": removed["role"]})
    web_log.emit_request("user_deleted", request, status=303, actor=actor,
                         user_id=user_id)
    return RedirectResponse("/settings/users?notice=user_deleted", status_code=303)
