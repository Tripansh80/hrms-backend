"""Employee creation must never manufacture a shared login password."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.context import RequestContext
from app.core.permissions import DataScope
from app.domains.employees import service


class Result:
    def __init__(self, row=None, values=None):
        self.row = row
        self.values = values or []

    def mappings(self):
        return self

    def scalars(self):
        return self

    def all(self):
        return self.values

    def one(self):
        return self.row


class Database:
    def __init__(self, existing=False):
        self.calls = []
        self.role = uuid.uuid4()
        self.user = uuid.uuid4()
        self.existing = existing

    def begin(self):
        class Transaction:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

        return Transaction()

    async def scalar(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params or {}))
        if "count(*) FROM employees" in sql:
            return 0
        if "limits_json" in sql:
            return 100
        if "name='Employee'" in sql:
            return self.role
        if "INSERT INTO users" in sql:
            return self.user
        if "SELECT status FROM tenant_memberships" in sql:
            return "active" if self.existing else None
        if "SELECT slug FROM tenants" in sql:
            return "test-workspace"
        return None

    async def execute(self, statement, params=None):
        sql = str(statement)
        params = params or {}
        self.calls.append((sql, params))
        if "SELECT id FROM roles" in sql:
            return Result(values=[self.role])
        if "SELECT DISTINCT p.code" in sql:
            return Result(values=["employees.read"])
        if "INSERT INTO employees(" in sql:
            keys = [
                "phone",
                "department_id",
                "team_id",
                "manager_id",
                "location_id",
                "work_schedule_id",
                "designation",
                "exit_date",
            ]
            return Result(row={**dict.fromkeys(keys), "id": uuid.uuid4(), **params})
        return Result()


@pytest.mark.parametrize("feature_enabled", [False, True])
@pytest.mark.parametrize("invitation", [False, True])
async def test_creation_is_record_only_or_invited_never_shared_password(
    monkeypatch, feature_enabled, invitation
):
    db = Database()
    monkeypatch.setattr(
        service,
        "get_settings",
        lambda: SimpleNamespace(feature_employee_invitations=feature_enabled, env="test"),
    )
    monkeypatch.setattr(service, "resolve_scope", AsyncMock(return_value=DataScope.ALL))
    monkeypatch.setattr(service, "_validate_employee_refs", AsyncMock())
    monkeypatch.setattr(service, "_start_onboarding_workflow", AsyncMock())
    monkeypatch.setattr(service, "_audit", AsyncMock())
    queue = AsyncMock()
    monkeypatch.setattr(service.notification_service, "queue_invitation", queue)
    ctx = RequestContext(uuid.uuid4(), uuid.uuid4(), frozenset({"employees.create", "employees.read"}))
    result = await service.create_employee(
        db,
        ctx,
        {
            "employee_no": "EMP1000",
            "first_name": "Test",
            "last_name": "Employee",
            "email": "test@example.com",
            "joining_date": "2030-01-01",
            "employment_type": "full_time",
            "status": "onboarding",
            "send_invitation": invitation,
        },
    )
    assert result["invitation_status"] == ("invited" if invitation else "not_invited")
    user_inserts = [(sql, values) for sql, values in db.calls if "INSERT INTO users" in sql]
    assert len(user_inserts) == int(invitation)
    assert all("password_hash" not in sql and "password" not in values for sql, values in user_inserts)
    if invitation:
        queue.assert_awaited_once()
        raw_token = queue.await_args.args[-1]
        stored = [values["hash"] for sql, values in db.calls if "INSERT INTO auth_tokens" in sql]
        assert len(stored) == 1 and stored[0] != raw_token
        membership_sql = [sql for sql, _ in db.calls if "INSERT INTO tenant_memberships" in sql]
        assert "'invited'" in membership_sql[0] and "'active'" not in membership_sql[0]
    else:
        queue.assert_not_awaited()
        assert result["user_id"] is None


from tests.unit.test_manager_workflows import data as workflow_data  # noqa: E402,F401


async def test_invitation_acceptance_activates_account_and_cannot_be_reused(workflow_data):
    from app.core.errors import Unauthorized
    from app.core.security import hash_token, verify_password
    from app.core.tenant import TenantContext
    from app.domains.auth.service import accept_invitation
    from tests.unit.test_manager_workflows import ident

    db = workflow_data
    db.conn.executescript("""
        ALTER TABLE users ADD COLUMN password_hash TEXT;
        ALTER TABLE users ADD COLUMN email_verified_at TEXT;
        ALTER TABLE tenant_memberships ADD COLUMN joined_at TEXT;
        CREATE TABLE auth_tokens(id TEXT,user_id TEXT,tenant_id TEXT,purpose TEXT,token_hash TEXT,expires_at TEXT,used_at TEXT);
        CREATE TABLE audit_logs(tenant_id TEXT,actor_user_id TEXT,action TEXT,entity_type TEXT,entity_id TEXT,source TEXT);
    """)
    db.conn.execute("UPDATE tenant_memberships SET status='invited' WHERE user_id=?", (ident("employee"),))
    token = "isolated-invitation-test-token"
    db.conn.execute(
        "INSERT INTO auth_tokens VALUES (?,?,?,'invitation',?,'2030-01-01',NULL)",
        (ident("invitation"), ident("employee"), ident("tenant"), hash_token(token)),
    )
    wrong_workspace = TenantContext(ident("another-workspace"), "other", "active", "UTC", "en")
    with pytest.raises(Unauthorized):
        await accept_invitation(db, wrong_workspace, token, "long-test-password")
    tenant = TenantContext(ident("tenant"), "test-workspace", "active", "UTC", "en")
    await accept_invitation(db, tenant, token, "long-test-password")
    password_hash = db.conn.execute(
        "SELECT password_hash FROM users WHERE id=?", (ident("employee"),)
    ).fetchone()[0]
    assert verify_password(password_hash, "long-test-password")
    assert (
        db.conn.execute(
            "SELECT status FROM tenant_memberships WHERE user_id=?", (ident("employee"),)
        ).fetchone()[0]
        == "active"
    )
    with pytest.raises(Unauthorized):
        await accept_invitation(db, tenant, token, "another-test-password")
