"""Path-selected tenants keep session cookies and authorization isolated."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request as StarletteRequest

from app.core import context, tenant
from app.core.errors import NotFound, Unauthorized
from app.db.session import get_db, get_platform_db
from app.domains.auth import router as auth_router
from app.domains.notifications.service import queue_invitation
from app.main import create_app


def workspace(slug: str) -> tenant.TenantContext:
    return tenant.TenantContext(uuid.uuid4(), slug, "active", "UTC", "en")


def request(slug: str | None = None) -> StarletteRequest:
    return StarletteRequest(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"host", b"api.example.com")],
            "path_params": {"workspace_slug": slug} if slug is not None else {},
        }
    )


@pytest.fixture
def workspace_lookup(monkeypatch):
    tenants = {slug: workspace(slug) for slug in ("acme", "northwind")}
    lookup = AsyncMock(side_effect=lambda target: tenants.get(target.slug))
    monkeypatch.setattr(tenant, "_lookup", lookup)
    monkeypatch.setattr(
        tenant, "get_settings", lambda: SimpleNamespace(redis_enabled=False, base_domain="example.com")
    )
    return tenants, lookup


async def test_path_selects_tenant_and_ignores_host_and_headers(workspace_lookup):
    tenants, lookup = workspace_lookup
    req = request("acme")
    req.scope["headers"].append((b"x-tenant-slug", b"northwind"))
    assert await tenant.get_tenant(req) == tenants["acme"]
    assert await tenant.get_tenant(req) == tenants["acme"]
    lookup.assert_awaited_once_with(tenant.HostTarget(slug="acme"))


@pytest.mark.parametrize("slug", ["signup", "find-workspace", "site", "api", "ACME", "a.b", "-bad", "x" * 64])
async def test_invalid_or_reserved_workspace_never_reaches_lookup(slug, workspace_lookup):
    _, lookup = workspace_lookup
    with pytest.raises(NotFound):
        await tenant.get_tenant(request(slug))
    lookup.assert_not_awaited()


async def test_unknown_workspace_is_not_found(workspace_lookup):
    with pytest.raises(NotFound):
        await tenant.get_tenant(request("missing"))


async def test_token_tenant_must_match_path_tenant(monkeypatch, workspace_lookup):
    tenants, _ = workspace_lookup
    claims = SimpleNamespace(tenant_id=tenants["acme"].id, user_id=uuid.uuid4())
    monkeypatch.setattr(context, "decode_access_token", lambda token: claims)
    permissions = AsyncMock(return_value=frozenset({"employees.read"}))
    monkeypatch.setattr(context, "load_permissions", permissions)
    with pytest.raises(Unauthorized) as error:
        await context.get_request_context(
            request("northwind"),
            tenants["northwind"],
            object(),
            HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-token"),
        )
    assert error.value.code == "auth.tenant_mismatch"
    permissions.assert_not_awaited()


async def test_public_endpoints_do_not_require_frontend_host_but_reject_workspace_context():
    tenant.require_public_route(request())
    with pytest.raises(NotFound):
        tenant.require_public_route(request("acme"))


async def test_scoped_login_refresh_and_logout_cookies(monkeypatch, workspace_lookup):
    app = create_app()

    async def no_database():
        yield object()

    app.dependency_overrides[get_db] = no_database
    monkeypatch.setattr(auth_router, "hit", AsyncMock())
    login = AsyncMock(return_value=("access", "refresh-acme", None))
    rotate = AsyncMock(return_value=("rotated-access", "rotated-refresh-acme"))
    monkeypatch.setattr(auth_router.service, "login", login)
    monkeypatch.setattr(auth_router.service, "rotate_refresh", rotate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api.example.com"
    ) as client:
        res = await client.post(
            "/workspaces/acme/auth/login", json={"email": "user@example.com", "password": "password"}
        )
        assert res.status_code == 200
        assert "Path=/workspaces/acme/auth" in res.headers["set-cookie"]
        res = await client.post("/workspaces/northwind/auth/refresh")
        assert res.status_code == 401
        rotate.assert_not_awaited()
        res = await client.post("/workspaces/acme/auth/refresh")
        assert res.status_code == 200
        assert rotate.await_args.args[2] == "refresh-acme"
        assert "Path=/workspaces/acme/auth" in res.headers["set-cookie"]
        # Logout-all deletes the cookie on precisely the same path.
        from app.core.context import get_request_context

        app.dependency_overrides[get_request_context] = lambda: SimpleNamespace(
            tenant_id=uuid.uuid4(), user_id=uuid.uuid4()
        )

        # Use a small stub session for the update operation.
        class Transaction:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class Session:
            def begin(self):
                return Transaction()

            execute = AsyncMock()

        async def logout_database():
            yield Session()

        app.dependency_overrides[get_db] = logout_database
        res = await client.post("/workspaces/acme/auth/logout-all")
        assert res.status_code == 204
        assert "Path=/workspaces/acme/auth" in res.headers["set-cookie"]
        assert 'hrms_refresh=""' in res.headers["set-cookie"]


async def test_public_signup_and_reserved_names_on_upstream_api_host(monkeypatch):
    from app.domains.tenants import router as tenants_router

    app = create_app()

    async def no_database():
        yield SimpleNamespace(scalar=AsyncMock(return_value=False))

    app.dependency_overrides[get_platform_db] = no_database
    monkeypatch.setattr(tenants_router, "hit", AsyncMock())
    signup = AsyncMock(return_value=str(uuid.uuid4()))
    monkeypatch.setattr(tenants_router, "signup", signup)
    payload = {
        "name": "Acme",
        "slug": "acme",
        "owner_email": "owner@example.com",
        "owner_full_name": "Acme Owner",
        "password": "a-long-password",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api.example.com"
    ) as client:
        assert (await client.post("/tenants/signup", json=payload)).status_code == 201
        assert (await client.post("/workspaces/acme/tenants/signup", json=payload)).status_code == 404
        payload["slug"] = "pricing"
        assert (await client.post("/tenants/signup", json=payload)).status_code == 422
        assert (await client.get("/tenants/check-slug?slug=find-workspace")).json() == {"available": False}
    signup.assert_awaited_once()


async def test_invitation_uses_frontend_origin_and_workspace_path(monkeypatch):
    from app.domains.notifications import service

    monkeypatch.setattr(
        service,
        "get_settings",
        lambda: SimpleNamespace(
            env="prod", base_domain="api.example.com", frontend_url="https://hrapilot.anshreesolution.tech/"
        ),
    )
    db = SimpleNamespace(execute=AsyncMock())
    await queue_invitation(db, uuid.uuid4(), uuid.uuid4(), "acme", "User", "invite-token")
    payload = json.loads(db.execute.await_args.args[1]["payload"])
    assert (
        payload["invite_url"] == "https://hrapilot.anshreesolution.tech/acme/accept-invite?token=invite-token"
    )
