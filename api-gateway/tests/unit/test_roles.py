"""
Which role may call what (#19). Any valid token can browse, search, use the AI, and place orders.
Everything else needs `admin`, including endpoints nobody has listed in app/auth/roles.py.
"""
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from httpx import ASGITransport, AsyncClient
from app.auth.keycloak import verify_token
from app.main import app
from app.middleware.rate_limit import limiter

USER = {"sub": "u1", "realm_access": {"roles": ["user"]}}
ADMIN = {"sub": "a1", "realm_access": {"roles": ["user", "admin"]}}

ANY_USER = [
    ("GET", "/api/products"),
    ("GET", "/api/products/abc"),
    ("GET", "/api/products/search?q=x"),
    ("GET", "/api/inventory"),
    ("GET", "/api/inventory/p1"),
    ("GET", "/api/inventory/p1/check?quantity=1"),
    ("GET", "/api/search?q=x"),
    ("GET", "/api/search/autocomplete?q=x"),
    ("POST", "/api/ai/chat"),
    ("GET", "/api/ai/recommendations"),
    ("POST", "/api/ai/suggest"),
    ("POST", "/api/orders"),
    ("GET", "/api/orders/o1"),
    ("GET", "/api/orders/user/a@example.com"),
    ("PATCH", "/api/orders/o1/cancel"),
]
ADMIN_ONLY = [
    ("POST", "/api/products"),
    ("PUT", "/api/products/abc"),
    ("DELETE", "/api/products/abc"),
    ("POST", "/api/inventory"),
    ("PUT", "/api/inventory/p1"),
    ("DELETE", "/api/inventory/p1"),
    ("PATCH", "/api/inventory/p1/reduce"),
    ("PATCH", "/api/inventory/p1/restock"),
    ("POST", "/api/inventory/reservations"),
    ("POST", "/api/inventory/reservations/release"),
    ("GET", "/api/orders"),
    ("GET", "/api/orders/"),
    ("PATCH", "/api/orders/o1/status"),
    # Not real endpoints: anything unknown must need admin
    ("DELETE", "/api/orders/o1"),
    ("GET", "/api/orders/o1/new-endpoint"),
]


@pytest.fixture(autouse=True)
def clean_state():
    limiter.reset()
    yield
    limiter.reset()
    app.dependency_overrides.clear()


async def send(method, path, token):
    """Returns the response and the mocked call to the backend."""
    app.dependency_overrides[verify_token] = lambda: token
    backend = AsyncMock(return_value=MagicMock(
        status_code=200, content=b"{}", headers={"content-type": "application/json"}))
    with patch("app.main.http_client", MagicMock(request=backend)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.request(method, path), backend


@pytest.mark.parametrize("method,path", ANY_USER)
async def test_any_user_is_allowed(method, path):
    resp, backend = await send(method, path, USER)
    assert resp.status_code == 200
    backend.assert_awaited_once()


@pytest.mark.parametrize("method,path", ADMIN_ONLY)
async def test_user_is_refused_and_backend_not_called(method, path):
    resp, backend = await send(method, path, USER)
    assert resp.status_code == 403
    assert "admin" in resp.json()["detail"]
    backend.assert_not_awaited()


@pytest.mark.parametrize("method,path", ANY_USER + ADMIN_ONLY)
async def test_admin_is_allowed(method, path):
    resp, _ = await send(method, path, ADMIN)
    assert resp.status_code == 200


@pytest.mark.parametrize("token", [
    {"sub": "x"},
    {"sub": "x", "realm_access": {}},
    {"sub": "x", "realm_access": {"roles": ["administrator"]}},
    {"sub": "x", "resource_access": {"account": {"roles": ["admin"]}}},  # admin of another client
])
async def test_only_the_realm_admin_role_counts(token):
    resp, _ = await send("POST", "/api/products", token)
    assert resp.status_code == 403


async def test_auth_disabled_allows_everything():
    # AUTH_ENABLED is False in tests, so the real verify_token returns the dev user
    dev_user = await verify_token(MagicMock())
    resp, _ = await send("DELETE", "/api/products/abc", dev_user)
    assert resp.status_code == 200


# The role is checked on the decoded path, so the backend must receive exactly that path

@pytest.mark.parametrize("path", [
    "/api/products/%2e%2e/orders",
    "/api/products/x/%2e%2e/%2e%2e/orders",
    "/api/ai/%2e%2e/products",
    "/api/search/%2e/x",
])
async def test_dot_segments_are_refused(path):
    resp, backend = await send("GET", path, USER)
    assert resp.status_code == 400
    backend.assert_not_awaited()


@pytest.mark.parametrize("sent,forwarded", [
    ("/api/orders/o1%252Fstatus%3F/cancel", "/api/orders/o1%252Fstatus%3F/cancel"),
    ("/api/orders/o1%23/cancel", "/api/orders/o1%23/cancel"),
    ("/api/orders/user/a%40example.com", "/api/orders/user/a%40example.com"),
])
async def test_special_characters_stay_encoded(sent, forwarded):
    method = "PATCH" if sent.endswith("/cancel") else "GET"
    resp, backend = await send(method, sent, USER)
    assert resp.status_code == 200
    assert backend.await_args.kwargs["url"].endswith(":8002" + forwarded)
