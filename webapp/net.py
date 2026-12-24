"""Client IP extraction shared by auth, password changes and request logging.

Kept as a leaf module (stdlib only) so ``web_log`` can import it without creating a cycle back
into the route modules.
"""
from __future__ import annotations

import ipaddress



def valid_ip(value: str) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None



def client_ip(request) -> str:
    """The peer address the proxy saw, not an attacker-supplied forwarded entry.

    nginx overwrites ``X-Real-IP`` with ``$remote_addr`` and *appends* the peer to any client
    ``X-Forwarded-For`` header. So the left-most forwarded entry is client-controlled (rotating
    it would reset the login throttle); prefer ``X-Real-IP`` and then the right-most forwarded
    entry, which is the address the closest proxy actually saw.
    """
    real = valid_ip(request.headers.get("x-real-ip", ""))
    if real:
        return real
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        for entry in reversed(forwarded.split(",")):
            candidate = valid_ip(entry)
            if candidate:
                return candidate
    return request.client.host if request.client else "unknown"
