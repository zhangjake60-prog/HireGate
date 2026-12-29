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
        data["decision"] = "REVIEW"
        data["evidence_ids"] = ["EV-01", "EV-02", "EV-03"]
        data["watch_note"] = "核对年限，HR：张小华，13987654321"
        return json.dumps(data, ensure_ascii=False)

    monkeypatch.setattr(matcher, "request_extraction", extract)
    monkeypatch.setattr(config, "llm_config", lambda: config.LLMConfig(api_key="fake"))


def _seed_legacy_v1(store, task_id, *, a_score=72, b_score=85, gap="K8s  运维。", extra_gap=None):
    dims = [
        {"dim_key": "ai_workflow_architecture", "jd_priority": "MUST",
         "evidence_status": "HARD_GAP" if extra_gap else "MATCHED",
         "dim_score": 15 if extra_gap else 90, "evidence_ids": ["EV-02"], "matched_max_level": "L4",
         "short_reason": "负责工作流", "gap_or_risk": extra_gap or ""},
        {"dim_key": "engineering_stack_fit", "jd_priority": "MUST", "evidence_status": "EVIDENCE_MISSING",
         "dim_score": 40, "evidence_ids": [], "matched_max_level": None,
         "short_reason": "要求运维", "gap_or_risk": gap},
    ]
    payload = {
        "schema_version": "eval.v1",
        "eval_status": "SCORED",
        "salary": "",
        "track_a_score": a_score,
        "track_a_decision": "REVIEW",
        "track_b_score": b_score,
        "track_b_decision": "REVIEW",
        "matched_evidence_ids": ["EV-01", "EV-02", "EV-03", "EV-10", "EV-99"],
        "evidence_levels": {"EV-01": "L4", "EV-02": "L4", "EV-03": "L4", "EV-10": "L1", "EV-99": "L0"},
        "dimensions": dims,
        "overall": {"card_risk_line": "核对年限", "pitch_angles": []},
        "guardrail_audit": {"caps": {"track_a": a_score}},
    }
    with store.transaction(write=True) as db:
        db.execute(
            "UPDATE evaluations SET eval_config_version='eval.v1', result=?, eval_status='SCORED', "
            "track_a_score=?, track_b_score=?, track_a_decision='REVIEW', track_b_decision='REVIEW' "
            "WHERE evaluation_id=?",
            (json.dumps(payload, ensure_ascii=False), a_score, b_score, task_id),
        )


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


def test_sql_filters_before_paging_and_bounds(api, store, scored):
    submit(api, "pending", is_complete=False)
    submit(api, "skip", salary="8-11K")
    good_v2 = submit(api, "good-v2")
    legacy_v1 = submit(api, "legacy-v1")
    _seed_legacy_v1(store, legacy_v1["task_id"], a_score=72, b_score=85)
    assert get(api, limit=1, eval_status="SCORED")["items"][0]["job_id"] == good_v2["job_id"]
    assert len(get(api, eval_status="SCORED")["items"]) == 2
    assert get(api, status="pending_content")["items"][0]["eval_status"] is None
    # Historical eval.v1 integer scores remain filterable; eval.v2 NULL scores never break SQL filters.
    assert get(api, min_score=73, track="a")["items"] == []
    assert get(api, min_score=73, track="b") == get(api, min_score=73)
    assert [i["job_id"] for i in get(api, min_score=73)["items"]] == [legacy_v1["job_id"]]
    assert get(api, track="a", min_score=72)["items"][0]["track_a_score"] == 72
    assert not get(api, status="approved", min_score=0)["items"]
    for params in [{"limit": 51}, {"limit": 0}, {"cursor": "!!!!"}, {"cursor": "AAAAAAAAAAA"},
                   {"cursor": "__________8"}, {"track": "c"}, {"min_score": -1}, {"min_score": 101},
                   {"status": "all"}, {"eval_status": "done"}, {"owner_id": "other"}]:
        assert api.get(BASE + "jobs", params=params).status_code == 422


def test_market_counts_active_only_and_handles_old_results(api, store, scored):
    old = submit(api, "change")
    current_v1 = submit(api, "change", text=TEXT + "还负责写测试用例。")
    assert current_v1["task_id"] != old["task_id"]
    assert api.get(BASE + "tasks/" + old["task_id"] + "?view=brief").status_code == 404
    backend_v1 = submit(api, "backend", title="AI 后端研发工程师")
    v2_job = submit(api, "v2-role", title="AI 工作流顾问")
    submit(api, "reject", salary="8-10K")
    for i, payload in enumerate((None, '{"score":null}', '{broken', '[]',
                                 '{"schema_version":"eval.v1"}', '{"schema_version":"eval.v2"}')):
        job = submit(api, f"old{i}")
        with store.transaction(write=True) as db:
            db.execute("UPDATE evaluations SET result=? WHERE evaluation_id=?", (payload, job["task_id"]))
    _seed_legacy_v1(store, current_v1["task_id"], gap="K8s  运维。", extra_gap="缺客户交付")
    _seed_legacy_v1(store, backend_v1["task_id"], gap="Ｋ８Ｓ 运维")
    report = get(api, "analytics/market")
    assert report == get(api, "analytics/market")
    assert report["totals"] == {
        "jobs": 10, "status": {"pending_approval": 10}, "origin_source": {"手动": 10},
        "eval_status": {"SCORED": 3, "HARD_REJECTED": 1}, "track_a_decision": {"REVIEW": 3, "SKIP": 1},
        "track_b_decision": {"REVIEW": 3, "SKIP": 1},
    }
    assert report["hard_reject_breakdown"] == {"月薪上限低于 12000 元": 1}
    assert report["evidence_hit_frequency"] == {"EV-01": 3, "EV-02": 3, "EV-03": 3}
    assert report["top_missing_skills"] == [
        {"dim_key": "engineering_stack_fit", "gap_or_risk": "k8s 运维", "count": 2},
        {"dim_key": "track_a", "gap_or_risk": "封顶 72 分（必需项证据不足）", "count": 2},
        {"dim_key": "ai_workflow_architecture", "gap_or_risk": "缺客户交付", "count": 1},
    ]
    assert [r["title"] for r in report["hidden_ai_roles"]] == [HIDDEN, "AI 工作流顾问"]
    scored_items = get(api, eval_status="SCORED")["items"]
    assert len(scored_items) == 3
    v2_item = next(item for item in scored_items if item["job_id"] == v2_job["job_id"])
    assert v2_item["track_a_score"] is v2_item["track_b_score"] is None
    assert v2_item["track_a_decision"] == v2_item["track_b_decision"] == "REVIEW"
    for item in get(api)["items"][4:]:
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
