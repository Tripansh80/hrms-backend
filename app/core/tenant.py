"""Resolve the workspace selected by the API path.

New clients use /workspaces/{workspace_slug}/... . Legacy host-based API
requests remain supported during rollout. Headers and request bodies never
select a tenant; authentication still verifies the token's tenant membership.
"""

import json
import re
import uuid
from dataclasses import asdict, dataclass

from fastapi import Request
from sqlalchemy import text

from app.core.config import get_settings
from app.core.errors import AppError, NotFound
from app.core.redis import get_redis, tenant_slug_key

TENANT_CACHE_TTL_SECONDS = 60

# Keep in sync with the frontend's RESERVED_WORKSPACE_SLUGS.
RESERVED_WORKSPACE_SLUGS = {
    "www",
    "api",
    "app",
    "admin",
    "mail",
    "static",
    "assets",
    "status",
    "docs",
    "site",
    "tenant",
    "platform",
    "signup",
    "pricing",
    "find-workspace",
    "org-poc",
    "login",
    "logout",
    "health",
    "ready",
    "_next",
    "_not-found",
}


def valid_workspace_slug(slug: str) -> bool:
    return (
        bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", slug))
        and slug not in RESERVED_WORKSPACE_SLUGS
    )


def validate_workspace_path(workspace_slug: str) -> None:
    """Declare the scoped route parameter for OpenAPI and reject invalid names."""
    if not valid_workspace_slug(workspace_slug):
        raise NotFound(code="tenant.not_found")


@dataclass(frozen=True, slots=True)
class TenantContext:
    id: uuid.UUID
    slug: str
    status: str
    timezone: str
    locale: str


class TenantSuspended(AppError):
    status_code, code, message = 403, "tenant.suspended", "This workspace is suspended"


@dataclass(frozen=True, slots=True)
class HostTarget:
    slug: str | None = None
    custom_domain: str | None = None

    @property
    def is_root(self) -> bool:
        return self.slug is None and self.custom_domain is None


def parse_host(host: str, base_domain: str) -> HostTarget:
    """`acme.myhrm.com` -> slug; `myhrm.com` / `www.myhrm.com` -> root; anything else -> custom domain."""
    host = host.strip().lower().rstrip(".").rsplit(":", 1)[0] if host else ""
    if not host or host in (base_domain, f"www.{base_domain}"):
        return HostTarget()
    suffix = f".{base_domain}"
    if host.endswith(suffix):
        label = host[: -len(suffix)]
        if not label or "." in label:  # nested subdomains are not tenants
            raise NotFound(code="tenant.not_found")
        return HostTarget(slug=label)
    return HostTarget(custom_domain=host)


async def _lookup(target: HostTarget) -> TenantContext | None:
    # Imported here to avoid a cycle: db.session depends on this module.
    from app.db.session import api_engine

    async with api_engine().connect() as conn:
        row = (
            (
                await conn.execute(
                    text("SELECT id, slug, status, timezone, locale FROM resolve_tenant(:slug, :domain)"),
                    {"slug": target.slug or "", "domain": target.custom_domain},
                )
            )
            .mappings()
            .first()
        )
    return TenantContext(**row) if row else None


async def resolve_host(host: str) -> TenantContext:
    return await resolve_target(parse_host(host, get_settings().base_domain))


async def resolve_target(target: HostTarget) -> TenantContext:
    if target.is_root:
        raise NotFound("This endpoint requires a workspace", code="tenant.required")

    if get_settings().redis_enabled:
        redis = get_redis()
        key = tenant_slug_key(target.slug or f"domain:{target.custom_domain}")
        cached = await redis.get(key)
        if cached:
            data = json.loads(cached)
            tenant = TenantContext(**{**data, "id": uuid.UUID(data["id"])}) if data else None
        else:
            tenant = await _lookup(target)
            payload = {**asdict(tenant), "id": str(tenant.id)} if tenant else {}
            await redis.set(key, json.dumps(payload), ex=TENANT_CACHE_TTL_SECONDS)
    else:
        tenant = await _lookup(target)

    if tenant is None or tenant.status in ("pending", "cancelled"):
        raise NotFound(code="tenant.not_found")
    if tenant.status == "suspended":
        raise TenantSuspended()
    return tenant


async def get_tenant(request: Request) -> TenantContext:
    """FastAPI dependency. Cached on request.state so it resolves once per request."""
    tenant: TenantContext | None = getattr(request.state, "tenant", None)
    if tenant is None:
        slug = request.path_params.get("workspace_slug")
        if slug is not None:
            if not valid_workspace_slug(slug):
                raise NotFound(code="tenant.not_found")
            tenant = await resolve_target(HostTarget(slug=slug))
        else:
            tenant = await resolve_host(request.headers.get("host", ""))
        request.state.tenant = tenant
    return tenant


def require_public_route(request: Request) -> None:
    """Signup/platform operations are public API paths, never workspace paths.

    The upstream Host may be an API subdomain or VPS IP; it no longer has to
    match the frontend domain. Browser-supplied tenant headers are ignored.
    """
    if "workspace_slug" in request.path_params:
        raise NotFound()
