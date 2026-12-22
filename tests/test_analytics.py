import json

import pytest

from app import config, jobs, matcher
from app.store import CONTACT_EXTRA, public_text
from scripts.run_calibration import mock_extraction

BASE = "/api/v1/"
TEXT = "杭州智能应用，负责企业工作流的需求对接、方案评审、数据清洗和交付验收。"
HIDDEN = "企业 Agent 产品经理"
PRIVATE = ("联系人：李雷，HR：张小华，手机：13987654321，邮箱：hr@example.org，微信：contact9988，"
           "https://user:pass@example.org/private?x=y ou_owner sk-secret client_token=foo")
CARD_FIELDS = {"job_id", "origin_source", "company", "title", "location", "salary", "status",
               "application_status", "eval_status", "track_a_score", "track_a_decision", "track_b_score",
               "track_b_decision", "matched_evidence_ids", "card_risk_line", "summary"}


def submit(api, name, **values):
    return api.post(BASE + "jobs/submit", json={"source_job_id": name, "title": HIDDEN,
                    "company": "示例", "text": TEXT, "origin_source": "手动", **values}).raise_for_status().json()


def get(api, path="jobs", **params):
    return api.get(BASE + path, params=params).raise_for_status().json()


@pytest.fixture
def scored(monkeypatch):
    def extract(job, profile, cfg):
        data = json.loads(mock_extraction(job.text, profile))
        for dim in data["dimensions"]:
            dim["dim_score"] = 90
        data["dimensions"][3].update(jd_priority="MUST", evidence_status="EVIDENCE_MISSING", evidence_ids=[], dim_score=40,
                                     gap_or_risk="K8s  运维。" if job.title == HIDDEN else "Ｋ８Ｓ 运维")
        data["overall"]["card_risk_line"] = "核对年限。" + PRIVATE[:100]
        return json.dumps(data)

    monkeypatch.setattr(matcher, "request_extraction", extract)
    monkeypatch.setattr(config, "llm_config", lambda: config.LLMConfig(api_key="fake"))


def assert_clean(value):
    raw = json.dumps(value, ensure_ascii=False)
    for marker in ("jd_text", "job_key", "client_token", "open_id", "hr_feedback", "contact9988",
                   "ou_owner", "sk-secret", "李雷", "张小华", "13987654321", "example.org", "private", TEXT):
        assert marker not in raw
    assert not any(p.search(raw) for p in (jobs.URL, jobs.CONTACT_UNAMBIGUOUS, jobs.SENSITIVE))


def test_redaction_preserves_hex_job_id_and_removes_mobile_numbers():
    job_id = "a4ec6b75994f47ddb14124251298cbad"
    assert jobs.SENSITIVE.search(job_id) is None
    assert CONTACT_EXTRA.search(job_id) is None
    assert public_text(job_id) == job_id
    mobile = "13987654321"
    assert jobs.redact(f"手机{mobile}，+86-{mobile}") == "手机 ， "
    assert public_text(f"+86-{mobile[:3]}-{mobile[3:7]}-{mobile[7:]}") == ""


def test_public_text_keeps_hr_roles_and_feedback_but_removes_contacts():
    for text in ("HR AI产品经理", "已发招呼，等HR查看", "HRBP 招聘系统"):
        assert public_text(text) == text
    for text in ("HR：张小华", "HRBP = 张小华", "王思文（HR）", "李立 HR", "张三 · HR"):
        assert public_text(text) == ""


def test_auth_pagination_scope_and_redaction(api, store, scored):
    for path in ("jobs", "analytics/market", "profile/summary"):
        assert api.get(BASE + path, headers={"Authorization": ""}).status_code == 401
    dirty = submit(api, "first", title=HIDDEN + " " + PRIVATE, company="甲 " + PRIVATE, text=TEXT + PRIVATE,
                   url="https://example.org/jobs?token=foo", location="杭州 " + PRIVATE,
                   salary="15-25K sk-secret", origin_source="手动 " + PRIVATE)
    store.update_tracking(dirty["job_id"], "已投 " + PRIVATE, "面试 " + PRIVATE)
    foreign = submit(api, "foreign")
    with store.transaction(write=True) as db:
        db.execute("UPDATE jobs SET owner_id='other' WHERE job_id=?", (foreign["job_id"],))
    second, third, fourth = (submit(api, str(i), is_complete=False) for i in range(3))
    first = get(api, limit=2)
    assert first["has_more"] and first["next_cursor"] and first == get(api, limit=2)
    last = get(api, limit=2, cursor=first["next_cursor"])
    assert last["next_cursor"] is None and not last["has_more"]
    items = first["items"] + last["items"]
    assert [i["job_id"] for i in items] == [j["job_id"] for j in (dirty, second, third, fourth)]
    assert all(set(card) == CARD_FIELDS for card in items)
    assert items[0]["title"] == HIDDEN and items[0]["application_status"] == "已投"
    assert items[0]["card_risk_line"].startswith("核对年限")
    assert items[1]["eval_status"] is None and items[1]["track_a_score"] is None
    assert_clean(items)
    report = get(api, "analytics/market")
    assert report["totals"]["jobs"] == 4
    assert len(report["hidden_ai_roles"]) == 1
    assert_clean(report)
    assert api.get(BASE + "jobs/" + foreign["job_id"] + "?view=brief").status_code == 404
    assert api.get(BASE + "tasks/" + foreign["task_id"] + "?view=brief").status_code == 404


def test_sql_filters_before_paging_and_bounds(api, scored):
    submit(api, "pending", is_complete=False)
    submit(api, "skip", salary="8-11K")
    good = submit(api, "good")
    assert get(api, limit=1, eval_status="SCORED")["items"][0]["job_id"] == good["job_id"]
    assert get(api, status="pending_content")["items"][0]["eval_status"] is None
    assert get(api, min_score=73, track="a")["items"] == []
    assert get(api, min_score=73, track="b") == get(api, min_score=73)
    assert len(get(api, min_score=73)["items"]) == 1
    assert get(api, track="a", min_score=72)["items"][0]["track_a_score"] == 72
    assert not get(api, status="approved", min_score=0)["items"]
    for params in [{"limit": 51}, {"limit": 0}, {"cursor": "!!!!"}, {"cursor": "AAAAAAAAAAA"},
                   {"cursor": "__________8"}, {"track": "c"}, {"min_score": -1}, {"min_score": 101},
                   {"status": "all"}, {"eval_status": "done"}, {"owner_id": "other"}]:
        assert api.get(BASE + "jobs", params=params).status_code == 422


def test_market_counts_active_only_and_handles_old_results(api, store, scored):
    old = submit(api, "change")
    current = submit(api, "change", text=TEXT + "还负责写测试用例。")
    assert current["task_id"] != old["task_id"]
    assert api.get(BASE + "tasks/" + old["task_id"] + "?view=brief").status_code == 404
    submit(api, "backend", title="AI 后端研发工程师")
    submit(api, "reject", salary="8-10K")
    for i, payload in enumerate((None, '{"score":null}', '{broken', '[]', '{"schema_version":"eval.v1"}')):
        job = submit(api, f"old{i}")
        with store.transaction(write=True) as db:
            db.execute("UPDATE evaluations SET result=? WHERE evaluation_id=?", (payload, job["task_id"]))
    with store.transaction(write=True) as db:
        eid = current["task_id"]
        data = json.loads(db.execute("SELECT result FROM evaluations WHERE evaluation_id=?", (eid,)).fetchone()[0])
        data["evidence_levels"].update({"EV-10": "L1", "EV-99": "L0"})
        data["matched_evidence_ids"].extend(["EV-01", "EV-10", "EV-99"])
        data["dimensions"][0].update(evidence_status="HARD_GAP", gap_or_risk="缺客户交付")
        db.execute("UPDATE evaluations SET result=? WHERE evaluation_id=?", (json.dumps(data), eid))
    report = get(api, "analytics/market")
    assert report == get(api, "analytics/market")
    assert report["totals"] == {
        "jobs": 8, "status": {"pending_approval": 8}, "origin_source": {"手动": 8},
        "eval_status": {"SCORED": 2, "HARD_REJECTED": 1}, "track_a_decision": {"REVIEW": 2, "SKIP": 1},
        "track_b_decision": {"REVIEW": 2, "SKIP": 1},
    }
    assert report["hard_reject_breakdown"] == {"月薪上限低于 12000 元": 1}
    assert report["evidence_hit_frequency"] == {"EV-01": 2, "EV-02": 2, "EV-03": 2}
    assert report["top_missing_skills"] == [
        {"dim_key": "engineering_stack_fit", "gap_or_risk": "k8s 运维", "count": 2},
        {"dim_key": "track_a", "gap_or_risk": "封顶 72 分（必需项证据不足）", "count": 2},
        {"dim_key": "ai_workflow_architecture", "gap_or_risk": "缺客户交付", "count": 1},
    ]
    assert [r["title"] for r in report["hidden_ai_roles"]] == [HIDDEN]
    assert len(get(api, eval_status="SCORED")["items"]) == 2
    for item in get(api)["items"][3:]:
        assert item["eval_status"] is None and item["matched_evidence_ids"] == []


def test_profile_projection_and_filters(api, monkeypatch):
    profile = config.load_profile()
    profile["owner_hard_constraints"]["open_id"] = "ou_owner"
    profile["owner_hard_constraints"]["education"]["private"] = "secret"
    profile["evidence_items"][0]["canonical_statement"] += " " + PRIVATE
    monkeypatch.setattr(config, "load_profile", lambda: profile)
    data = get(api, "profile/summary")
    assert_clean(data)
    assert set(data) == {"profile_version", "owner_hard_constraints", "evidence_items"}
    assert len(data["evidence_items"]) == len(profile["evidence_items"])
    assert all(set(i) == {"evidence_id", "category", "skill_name", "level", "canonical_statement",
                          "forbidden_claims"} for i in data["evidence_items"])
    assert [i["evidence_id"] for i in get(api, "profile/summary", min_level="L3")["evidence_items"]] == [
        "EV-01", "EV-02", "EV-03", "EV-04", "EV-07"]
    assert not get(api, "profile/summary", min_level="L3", evidence_id="EV-11")["evidence_items"]
    assert get(api, "profile/summary", evidence_id="EV-99")["evidence_items"][0]["level"] == "L0"
    for bad in ({"min_level": "L6"}, {"evidence_id": "EV-1"}, {"owner_id": "owner"}):
        assert api.get(BASE + "profile/summary", params=bad).status_code == 422
