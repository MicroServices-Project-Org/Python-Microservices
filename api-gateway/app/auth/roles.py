import logging
import re

from fastapi import Depends, HTTPException, Request, status

from app.auth.keycloak import verify_token

ADMIN_ROLE = "admin"

# What any logged-in user may call. Everything else needs the admin role, so an
# endpoint that is missing here is closed to customers rather than open.
ANY_USER = [
    ({"GET"}, re.compile(r"/api/(products|inventory|search)(/.*)?")),
    ({"GET", "POST"}, re.compile(r"/api/ai(/.*)?")),
    ({"POST"}, re.compile(r"/api/orders")),
    ({"GET"}, re.compile(r"/api/orders/(user/)?[^/]+")),
    ({"PATCH"}, re.compile(r"/api/orders/[^/]+/cancel")),
]


def _open_to_any_user(method: str, path: str) -> bool:
    return any(method in methods and pattern.fullmatch(path) for methods, pattern in ANY_USER)


async def authorize(request: Request, token: dict = Depends(verify_token)) -> dict:
    """FastAPI dependency: a valid token, plus the admin role where it's needed (else 403)."""
    # The decoded path, which is what _proxy_request forwards
    method, path = request.method, request.scope["path"]
    roles = (token.get("realm_access") or {}).get("roles") or []
    if ADMIN_ROLE in roles or _open_to_any_user(method, path):
        return token

    logging.warning("Refused %s %s for %s: needs the admin role", method, path, token.get("sub"))
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"This needs the '{ADMIN_ROLE}' role",
    )
