from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app import config
from app.evaluations import claim, record_result, reserve, settle
from app.store import Store

A = "杭州 AI 解决方案工程师。负责客户需求调研及工作流开发，要求熟悉 Python 和 API 对接。"
B = A.replace("工作流开发", "数据核对")


def race(n, fn):
    start = Barrier(n, timeout=5)

    def run(i):
        start.wait()
        return fn(i)

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(run, range(n)))


def submit(api, text=A, **data):
    return api.post("/api/v1/jobs/submit", json={"text": text, **data}).raise_for_status().json()


def click(api, approval, i=0, user="ou_owner", number=None):
    result = api.post(f"/api/v1/approvals/{approval['approval_id']}/decide", json={
        "open_id": user, "decision_round": number or approval["decision_round"],
        "decision": "rejected" if i % 2 else "approved",
    })
    return result.status_code


def test_null_id(api, store):
    a = submit(api, job_id=None, message_id="m1")
    b = submit(api, "  " + A.replace(" ", "  ") + "\n", job_id=None, message_id="m2")
    assert a["job_id"] == b["job_id"] and a["job_key"].startswith("fp:")
    assert a["approval_id"] == b["approval_id"]
    with store.transaction() as db:
        count = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        assert count == 1 and db.execute("SELECT COUNT(*) FROM inbound_messages").fetchone()[0] == 2
    print(f"1 NULL ID: jobs={count}")


def test_incomplete(api, store):
    rows = [submit(api, "招聘工程师，负责…"), submit(api, "https://example.org/job/18"),
            submit(api, A + "..."), submit(api, A, is_complete=False),
            submit(api, A + "岗位要求："), submit(api, A + "详情请见链接。")]
    assert all(r["status"] == "pending_content" and not r["task_id"] and not r["approval_id"] for r in rows)
    with store.transaction(write=True) as db:
        assert claim(db, rows[0]["job_id"], "p2", "cfg") is None
        counts = [db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                  for t in ("evaluations", "step_executions", "approvals", "outbox")]
        assert counts == [0, 0, 0, 0]
    print(f"2 pending_content={len(rows)}/{len(rows)} evaluations={counts[0]} steps={counts[1]}")


def test_atomic_claim(api, store, monkeypatch):
    monkeypatch.setattr(config, "profile_version", lambda: "p1")
    first = race(20, lambda _: submit(api))
    monkeypatch.setattr(config, "profile_version", lambda: "p2")
    second = race(20, lambda _: submit(api))
    counts = [sum(r["claimed"] for r in group) for group in (first, second)]
    assert counts == [1, 1]
    assert len({r["task_id"] for r in first + second}) == 2
    assert len({r["approval_id"] for r in first + second}) == 2
    assert click(api, first[0]) == 409
    assert api.get("/api/v1/tasks/" + first[0]["task_id"]).json()["active"] is False
    job = api.get("/api/v1/jobs/" + second[0]["job_id"]).json()
    assert job["task_id"] == second[0]["task_id"] and job["evaluation_count"] == 2
    print(f"3 claims: p1={counts[0]}/20 p2={counts[1]}/20")


def test_old_cards_and_empty_list(api, store, monkeypatch):
    a = submit(api, A, job_id="123")
    b = submit(api, B, job_id="123")
    again = submit(api, A, job_id="123")
    reopened = submit(api, A, job_id="123", reopen=True)
    cards = [a, b, again, reopened]
    assert len({c["job_id"] for c in cards}) == 1 and a["task_id"] == again["task_id"]
    assert [c["decision_round"] for c in cards] == [1, 2, 3, 4]
    results = [click(api, c) for c in cards[:3]]
    assert results == [409] * 3
    assert click(api, a, number=4) == click(api, reopened, number=3) == 409
    assert click(api, reopened, user="ou_stranger") == 403
    monkeypatch.setenv("FEISHU_ALLOWED_OPEN_IDS", "  , ,")
    monkeypatch.setattr(store, "allowed", config.allowed_ids())
    denied = race(20, lambda i: click(api, reopened, i))
    assert denied == [403] * 20
    monkeypatch.setattr(store, "allowed", frozenset({"ou_owner"}))
    with store.transaction(write=True) as db:
        assert db.execute("SELECT count(*) FROM approvals WHERE status='frozen'").fetchone()[0] == 3
        db.execute("UPDATE approvals SET expires_at=0 WHERE approval_id=?", (reopened["approval_id"],))
    assert click(api, reopened) == 409
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM decision_audit").fetchone()[0] == 0
    print(f"4 A->B->A + reopen: old accepted={results.count(200)} empty allowlist denied={denied.count(403)}/20")


def test_concurrent_decisions(api, store):
    approval = submit(api)
    clicks = race(20, lambda i: click(api, approval, i))
    assert clicks.count(200) == 1 and clicks.count(409) == 19
    with store.transaction() as db:
        audit = db.execute("SELECT * FROM decision_audit").fetchall()
        queued = db.execute("SELECT client_token FROM outbox WHERE kind='write_table'").fetchall()
        assert len(audit) == len(queued) == 1 and queued[0]["client_token"]
        assert audit[0]["decision"] == db.execute("SELECT status FROM jobs").fetchone()[0]
    print(f"5 decisions={clicks.count(200)}/20 audit={len(audit)} write_table={len(queued)}")


def test_budget_and_unknown(api, store):
    job = submit(api)
    with store.transaction(write=True) as db:
        lease = claim(db, job["job_id"], "new", "test")

    def take(i):
        with store.transaction(write=True) as db:
            return reserve(db, lease, f"s{i}", 30)

    taken = race(10, take)
    assert taken.count(True) == 3
    key = f"s{taken.index(True)}"
    with store.transaction(write=True) as db:
        assert settle(db, lease, key, actual_cost=None, workflow_run_id=None)
        assert not reserve(db, lease, key, 1)
        db.execute("UPDATE evaluations SET lease_until=0 WHERE evaluation_id=?", (lease.evaluation_id,))
        assert claim(db, job["job_id"], "new", "test") is None
    restarted = Store(store.path, store.allowed, initial_budget=100)
    with restarted.transaction() as db:
        balance = db.execute("SELECT balance FROM budget").fetchone()[0]
        state, held = db.execute("SELECT status,reserved FROM step_executions WHERE step_key=?", (key,)).fetchone()
        assert (balance, state, held) == (10, "UNKNOWN", 30)
    print(f"6 reservations={sum(taken)}/10 balance={balance} timeout={state} held={held}")


def test_late_attempt_and_old_profile_cannot_publish(api, store):
    job = submit(api)["job_id"]
    with store.transaction(write=True) as db:
        first = claim(db, job, "p2", "cfg")
        assert not claim(db, job, "p2", "cfg")
        db.execute("UPDATE evaluations SET lease_until=0 WHERE evaluation_id=?", (first.evaluation_id,))
        second = claim(db, job, "p2", "cfg")
        assert first.evaluation_id == second.evaluation_id and second.attempt_no == 2
        assert record_result(db, second, {"v": 2})
        assert not record_result(db, first, {"v": 1})
        pending = claim(db, job, "p3", "cfg")
        assert reserve(db, pending, "parse", 30)
        latest = claim(db, job, "p4", "cfg")
        assert record_result(db, latest, {"v": 4})
        assert not record_result(db, pending, {"v": 3})
        assert settle(db, pending, "parse", 8, "run-3")
        assert not settle(db, pending, "parse", 8, "run-3")
        assert db.execute("SELECT balance FROM budget").fetchone()[0] == 92
        assert db.execute("SELECT COUNT(*) FROM step_executions WHERE status='LATE'").fetchone()[0] == 2
    assert store.get_task(second.evaluation_id)["result"] == {"v": 2}
    assert store.get_task(store.get_job(job)["task_id"])["result"] == {"v": 4}


def test_message_scope_link_and_auth(api):
    assert api.get("/health").json() == {"status": "ok"}
    assert api.post("/api/v1/jobs/submit", json={"text": A}, headers={"Authorization": ""}).status_code == 401
    assert api.post("/api/v1/jobs/submit", json={"text": A, "owner_id": "other"}).status_code == 422
    link = "https://EXAMPLE.ORG:443/position/?b=2&utm_campaign=x&a=1#test"
    a = submit(api, link, message_id="x")
    replay = submit(api, B, message_id="x", reopen=True)
    assert replay["duplicate_message"] and replay["job_id"] == a["job_id"]
    completed = submit(api, A, url="https://example.org/position?a=1&b=2", tenant="b", message_id="x")
    assert completed["job_id"] == a["job_id"] and completed["status"] == "pending_approval"
    pasted = submit(api, "https://example.org/position?a=1&b=2，" + A)
    assert pasted["job_id"] == completed["job_id"] and pasted["status"] == "pending_approval"
    by_id = submit(api, A, job_id="a", url=link)
    assert by_id["job_key"] == "id:a" and by_id["job_id"] != completed["job_id"]
    other = submit(api, A, job_id="a", origin_source="other")
    assert by_id["job_id"] != other["job_id"]


def test_outbox_failure_rolls_back_decision_and_audit(api, store):
    import sqlite3
    import pytest

    a = submit(api)
    with store.transaction(write=True) as db:
        db.execute("""CREATE TRIGGER fail_write BEFORE INSERT ON outbox
                      BEGIN SELECT RAISE(ABORT,'outbox unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="outbox unavailable"):
        store.decide(a["approval_id"], 1, "ou_owner", "approved")
    with store.transaction(write=True) as db:
        assert db.execute("SELECT count(*) FROM decision_audit").fetchone()[0] == 0
        assert db.execute("SELECT status FROM approvals").fetchone()[0] == "pending"
        assert db.execute("SELECT status FROM jobs").fetchone()[0] == "pending_approval"
        db.execute("DROP TRIGGER fail_write")
    assert click(api, a) == 200
