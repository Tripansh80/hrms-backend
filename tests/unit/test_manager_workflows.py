"""Execute manager queries against isolated fixtures; no production services/data.

SQLite checks SQL predicates and balance mutations. PostgreSQL RLS and delivery
still need their own deployment integration checks.
"""

import sqlite3
import uuid
from datetime import date

import pytest

from app.core.context import RequestContext
from app.core.errors import Forbidden, NotFound
from app.domains.directory import service as directory
from app.domains.leave import service as leave
from app.domains.organization import service as organization
from app.domains.tasks import service as tasks


def ident(name):
    return uuid.uuid5(uuid.NAMESPACE_DNS, name)


sqlite3.register_adapter(uuid.UUID, str)
sqlite3.register_converter("DATE", lambda value: date.fromisoformat(value.decode()))


class Row(dict):
    def __getattr__(self, name):
        return self[name]


class Result:
    def __init__(self, cursor):
        self.rowcount = cursor.rowcount
        self.rows = []
        if cursor.description:
            keys = [item[0] for item in cursor.description]
            for values in cursor.fetchall():
                row = Row(zip(keys, values, strict=True))
                for key, value in row.items():
                    if isinstance(value, str) and (key == "id" or key.endswith("_id")):
                        try:
                            row[key] = uuid.UUID(value)
                        except ValueError:
                            pass
                self.rows.append(row)

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def first(self):
        return self.rows[0] if self.rows else None

    def one(self):
        assert len(self.rows) == 1
        return self.rows[0]

    def scalar_one_or_none(self):
        return next(iter(self.rows[0].values())) if self.rows else None

    def scalars(self):
        return type("Scalars", (), {"all": lambda _: [next(iter(row.values())) for row in self.rows]})()


class Database:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None, detect_types=sqlite3.PARSE_DECLTYPES)
        self.conn.create_function("now", 0, lambda: "2026-12-23 10:00:00")

    def begin(self):
        connection = self.conn

        class Transaction:
            async def __aenter__(self):
                connection.execute("BEGIN")

            async def __aexit__(self, error_type, *_):
                connection.execute("ROLLBACK" if error_type else "COMMIT")

        return Transaction()

    async def execute(self, statement, params=None):
        # SQLite has no row-lock syntax; locking/concurrency requires PostgreSQL tests.
        query = str(statement).replace(" FOR UPDATE", "")
        return Result(self.conn.execute(query, params or {}))

    async def scalar(self, statement, params=None):
        return (await self.execute(statement, params)).scalar_one_or_none()


@pytest.fixture
def data():
    db = Database()
    db.conn.executescript("""
        CREATE TABLE employees(id TEXT PRIMARY KEY,tenant_id TEXT,user_id TEXT,employee_no TEXT,
            first_name TEXT,last_name TEXT,email TEXT,designation TEXT,status TEXT DEFAULT 'active',
            manager_id TEXT,department_id TEXT,deleted_at TEXT,updated_at TEXT);
        CREATE TABLE departments(id TEXT PRIMARY KEY,tenant_id TEXT,name TEXT,parent_id TEXT,
            manager_id TEXT,deleted_at TEXT);
        CREATE TABLE users(id TEXT PRIMARY KEY,full_name TEXT,email TEXT,is_active BOOLEAN DEFAULT true);
        CREATE TABLE tenant_memberships(tenant_id TEXT,user_id TEXT,status TEXT,is_owner BOOLEAN DEFAULT false);
        CREATE TABLE roles(id TEXT PRIMARY KEY,name TEXT,data_scope TEXT,is_system BOOLEAN DEFAULT true);
        CREATE TABLE permissions(id TEXT PRIMARY KEY,code TEXT);
        CREATE TABLE user_roles(tenant_id TEXT,user_id TEXT,role_id TEXT);
        CREATE TABLE role_permissions(role_id TEXT,permission_id TEXT);
        CREATE TABLE employee_tasks(id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),tenant_id TEXT,
            title TEXT,description TEXT,assignee_employee_id TEXT,created_by TEXT,due_date DATE,
            status TEXT DEFAULT 'todo',created_at TEXT DEFAULT '2026-12-23',updated_at TEXT);
        CREATE TABLE notifications(id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),
            tenant_id TEXT,user_id TEXT,channel TEXT,type TEXT,template TEXT,payload_json TEXT,dedupe_key TEXT);
        CREATE TABLE leave_types(id TEXT PRIMARY KEY,tenant_id TEXT,name TEXT,code TEXT);
        CREATE TABLE leave_requests(id TEXT PRIMARY KEY,tenant_id TEXT,employee_id TEXT,leave_type_id TEXT,
            status TEXT,start_date DATE,end_date DATE,days NUMERIC,current_approver_id TEXT,created_at TEXT,
            decided_by TEXT,decided_at TEXT,decision_note TEXT,updated_at TEXT);
        CREATE TABLE leave_balances(id TEXT PRIMARY KEY,tenant_id TEXT,employee_id TEXT,leave_type_id TEXT,
            year INTEGER,allocated NUMERIC,used NUMERIC,pending NUMERIC,updated_at TEXT);
    """)
    tid = ident("tenant")
    for name in ["owner", "manager", "head", "employee", "unrelated"]:
        db.conn.execute("INSERT INTO users VALUES (?,?,?,true)", (ident(name), name, f"{name}@example.com"))
        db.conn.execute(
            "INSERT INTO tenant_memberships VALUES (?,?,'active',?)", (tid, ident(name), name == "owner")
        )
        db.conn.execute(
            "INSERT INTO employees(id,tenant_id,user_id,employee_no,first_name,last_name,email,manager_id,department_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                ident(name + "-employee"),
                tid,
                ident(name),
                name,
                name.title(),
                "Test",
                f"{name}@example.com",
                ident("manager-employee") if name == "employee" else None,
                ident("department") if name in {"manager", "employee", "head"} else None,
            ),
        )
    db.conn.execute(
        "INSERT INTO departments VALUES (?,?,?,NULL,?,NULL)",
        (ident("department"), tid, "Engineering", ident("head-employee")),
    )
    db.conn.execute(
        "INSERT INTO departments VALUES (?,?,?,NULL,?,NULL)",
        (ident("other-department"), tid, "Finance", ident("unrelated-employee")),
    )
    db.conn.execute("INSERT INTO permissions VALUES (?, 'leave.approve')", (ident("approve"),))
    for role, scope, names in [
        ("Manager", "managed", ["manager", "head", "unrelated"]),
        ("Admin", "all", ["owner"]),
    ]:
        db.conn.execute("INSERT INTO roles(id,name,data_scope) VALUES (?,?,?)", (ident(role), role, scope))
        db.conn.execute("INSERT INTO role_permissions VALUES (?,?)", (ident(role), ident("approve")))
        for name in names:
            db.conn.execute("INSERT INTO user_roles VALUES (?,?,?)", (tid, ident(name), ident(role)))
    db.conn.execute("INSERT INTO leave_types VALUES (?,?,?,?)", (ident("annual"), tid, "Annual", "ANNUAL"))
    db.conn.execute(
        "INSERT INTO leave_requests(id,tenant_id,employee_id,leave_type_id,status,start_date,end_date,days,current_approver_id,created_at) VALUES (?,?,?,?,'pending','2030-01-07','2030-01-08',2,?,'2026-12-23')",
        (ident("request"), tid, ident("employee-employee"), ident("annual"), ident("manager")),
    )
    db.conn.execute(
        "INSERT INTO leave_balances(id,tenant_id,employee_id,leave_type_id,year,allocated,used,pending) VALUES (?,?,?,?,2030,12,0,2)",
        (ident("balance"), tid, ident("employee-employee"), ident("annual")),
    )
    yield db
    db.conn.close()


def context(name="manager", *extra):
    return RequestContext(
        ident("tenant"), ident(name), frozenset({"employees.read", "leave.read", "leave.approve", *extra})
    )


async def test_manager_picker_only_includes_direct_reports(data):
    result = await tasks.list_assignees(data, context())
    assert [row["id"] for row in result] == [ident("employee-employee")]
    # A suspended direct report and a cross-workspace lookalike are excluded.
    data.conn.execute("UPDATE employees SET status='suspended' WHERE id=?", (ident("employee-employee"),))
    assert await tasks.list_assignees(data, context()) == []


async def test_owner_picker_can_assign_broadly_but_not_to_self(data):
    result = await tasks.list_assignees(data, context("owner", "tenant.update"))
    assert ident("owner-employee") not in {row["id"] for row in result}
    assert len(result) == 4


@pytest.mark.parametrize("assignee", ["manager", "unrelated", "owner"])
async def test_manager_cannot_forge_self_or_unrelated_assignment(data, assignee):
    with pytest.raises(Forbidden):
        await tasks.create_task(
            data,
            context(),
            {
                "title": "Team task",
                "description": None,
                "assignee_employee_id": ident(assignee + "-employee"),
                "due_date": None,
            },
        )
    assert data.conn.execute("SELECT count(*) FROM employee_tasks").fetchone()[0] == 0


async def test_manager_assigns_direct_report_and_assignee_sees_task(data):
    created = await tasks.create_task(
        data,
        context(),
        {
            "title": "Team task",
            "description": None,
            "assignee_employee_id": ident("employee-employee"),
            "due_date": None,
        },
    )
    own = await tasks.list_tasks(data, context("employee"), assigned_only=True)
    assert own[0]["id"] == created["id"]
    assert await tasks.list_tasks(data, context("unrelated"), assigned_only=True) == []


async def test_assignees_cannot_cross_workspace(data):
    data.conn.execute(
        "UPDATE employees SET tenant_id=? WHERE id=?", (ident("other-tenant"), ident("employee-employee"))
    )
    assert await tasks.list_assignees(data, context()) == []


async def test_direct_manager_precedes_department_head_and_owner(data):
    eligible = await leave._eligible_approvers(data, context("employee"), ident("employee-employee"))
    assert [row["id"] for row in eligible] == [ident("manager"), ident("head"), ident("owner")]
    data.conn.execute("UPDATE users SET is_active=false WHERE id=?", (ident("manager"),))
    assert (await leave._eligible_approvers(data, context("employee"), ident("employee-employee")))[0][
        "id"
    ] == ident("head")


async def test_managers_own_leave_routes_to_someone_else(data):
    eligible = await leave._eligible_approvers(data, context("manager"), ident("manager-employee"))
    assert ident("manager") not in {row["id"] for row in eligible}
    assert [row["id"] for row in eligible] == [ident("head"), ident("owner")]


async def test_department_counts_only_include_active_people(data):
    data.conn.execute(
        "UPDATE employees SET status='onboarding' WHERE department_id=?", (ident("department"),)
    )
    counts = await directory.department_tree(data, context("manager", "directory.read"))
    assert next(row for row in counts if row["id"] == ident("department"))["active_headcount"] == 0


async def test_manager_queue_and_approval_update_employee_and_balances(data):
    ctx = context()
    queue = await leave.list_requests(data, ctx, None, "pending", 100, approvals_only=True)
    assert [item["id"] for item in queue] == [ident("request")]
    assert queue[0]["requester_user_id"] == ident("employee")
    assert (
        await leave.list_requests(data, context("unrelated"), None, "pending", 100, approvals_only=True) == []
    )
    saved = await leave.decide_request(data, ctx, ident("request"), "approved", "Approved")
    assert saved["status"] == "approved"
    assert data.conn.execute("SELECT used,pending FROM leave_balances").fetchone() == (2, 0)
    assert await leave.list_requests(data, ctx, None, "pending", 100, approvals_only=True) == []
    employee_requests = await leave.list_requests(data, context("employee"), None, None, 50)
    assert employee_requests[0]["status"] == "approved"


async def test_rejection_releases_pending_balance(data):
    saved = await leave.decide_request(data, context(), ident("request"), "rejected", None)
    assert saved["status"] == "rejected"
    assert data.conn.execute("SELECT used,pending FROM leave_balances").fetchone() == (0, 0)


async def test_other_manager_cannot_decide_request(data):
    with pytest.raises(Forbidden):
        await leave.decide_request(data, context("unrelated"), ident("request"), "approved", None)
    assert data.conn.execute("SELECT used,pending FROM leave_balances").fetchone() == (0, 2)


async def test_manager_cannot_approve_own_request(data):
    data.conn.execute("UPDATE leave_requests SET employee_id=?", (ident("manager-employee"),))
    with pytest.raises(Forbidden) as error:
        await leave.decide_request(data, context(), ident("request"), "approved", None)
    assert error.value.code == "leave.self_approval"


async def test_department_head_can_remove_and_reassign_member(data):
    ctx = context("head")  # no employees.update permission
    await organization.remove_department_employee(data, ctx, ident("department"), ident("employee-employee"))
    assert (
        data.conn.execute(
            "SELECT department_id FROM employees WHERE id=?", (ident("employee-employee"),)
        ).fetchone()[0]
        is None
    )
    saved = await organization.assign_department_employee(
        data, ctx, ident("department"), ident("employee-employee")
    )
    assert saved["department_id"] == ident("department")


async def test_department_head_cannot_change_unrelated_department(data):
    from app.core.errors import AppError

    with pytest.raises(AppError):
        await organization.remove_department_employee(
            data, context("manager"), ident("other-department"), ident("unrelated-employee")
        )


async def test_cross_workspace_leave_is_not_found(data):
    ctx = RequestContext(ident("other-tenant"), ident("manager"), frozenset({"leave.approve"}))
    with pytest.raises(NotFound):
        await leave.decide_request(data, ctx, ident("request"), "approved", None)
