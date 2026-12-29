from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock

import certifi
import httpx
import pytest
from lark_oapi.api.bitable.v1 import CreateAppTableRecordResponse

from app import config, feishu_worker, matcher
from app.jobs import Submission
from app.parse_jds import parse_jds
from app.store import Store
from scripts import run_calibration as calibration

TEXT = "杭州 AI 应用开发，负责企业工作流的需求调研和上线交付，要求熟悉 HTTP API 与编程基础。"
JOB = {"title": "应用工程师", "company": "示例企业", "salary": "14-25K", "text": TEXT}
FEISHU = {"channel": "feishu", "sender_open_id": "ou_owner"}


@pytest.fixture(scope="module")
def sample_file(tmp_path_factory):
    path = config.ROOT / "day1_jds_10.md"
    if path.is_file():
        return path
    # Keep the calibration flow runnable without the private Day 1 jobs.
    path = tmp_path_factory.mktemp("calibration") / path.name
    bodies = [f"{TEXT} 项目{i}。" for i in range(7)] + [TEXT + "仅限在校生。", TEXT + "无薪实习。", ""]
    path.write_text("".join(
        f"## JD-{i:02d}\n<<<JD正文开始>>>\n{body}\n<<<JD正文结束>>>\n"
        for i, body in enumerate(bodies, 1)), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def samples(sample_file):
    return parse_jds(sample_file)


def submit(api, **fields):
    return api.post("/api/v1/jobs/submit", json={**JOB, **fields}).raise_for_status().json()


def get_task(api, job):
    return api.get("/api/v1/tasks/" + job["task_id"]).raise_for_status().json()


def model_response(content=None):
    if content is None:
        content = calibration.mock_extraction(TEXT, config.load_profile())
    return httpx.Response(200, request=httpx.Request("POST", "https://test.invalid"),
                          json={"choices": [{"message": {"content": content}}]})


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    mock = Mock(return_value=model_response())
    monkeypatch.setattr(httpx, "post", mock)
    return mock


def test_no_key_tech_review_card(api, store, monkeypatch):
    post = Mock(side_effect=AssertionError("no network without a key"))
    monkeypatch.setattr(httpx, "post", post)
    job = submit(api, **FEISHU)
    task = get_task(api, job)
    assert task["eval_status"] == matcher.TECH_ERROR and "LLM_API_KEY" in task["tech_error_reason"]
    assert task["result"]["schema_version"] == "eval.v2"
    assert task["track_a_score"] is task["track_b_score"] is task["result"]["score"] is None
    item = api.post("/internal/cards/claim").json()
    card = feishu_worker.card_content(item)
    assert card["schema"] == "2.0" and "elements" not in card
    assert card["header"]["title"]["content"] == "示例企业 · 应用工程师"
    assert card["header"]["template"] == "orange"
    text = card["body"]["elements"][0]["content"]
    assert text.splitlines()[0] == "**14-25K · 杭州 · 评估异常**"
    assert "**原因**：未配置 LLM_API_KEY" in text and "命中证据" not in text
    assert "**工作**：" in text and "**适配结论**" not in text
    assert "TECH_REVIEW" not in str(card)
    action_row = next(el for el in card["body"]["elements"] if el["tag"] == "column_set")
    assert "client_token" not in str(card) and len(action_row["columns"]) == 2
    post.assert_not_called()
    with store.transaction() as db:
        assert db.execute("SELECT balance FROM budget").fetchone()[0] == 100


def test_pasted_header_and_salary_revision(api):
    text = "公司名称：示例企业\n职位名称：应用工程师\n月薪：14-25K\n" + TEXT
    submit(api, text=text, title="", company="", salary="", **FEISHU)
    card = feishu_worker.card_content(api.post("/internal/cards/claim").json())
    assert card["header"]["title"]["content"] == "示例企业 · 应用工程师"
    front = card["body"]["elements"][0]["content"]
    assert front.splitlines()[0].startswith("**14-25K · 杭州 · ")
    assert "**工作**：杭州 AI 应用开发" in front and "公司名称：" not in front
    before = submit(api)
    revised = submit(api, salary="8-11K")
    assert before["job_id"] == revised["job_id"] and before["task_id"] != revised["task_id"]
    assert get_task(api, revised)["eval_status"] == "HARD_REJECTED"
    assert api.post(f"/api/v1/approvals/{before['approval_id']}/decide",
                    json={"decision": "approved", "decision_round": 1, "open_id": "ou_owner"}).status_code == 409


def test_live_config_guarded_public_payload_and_bitable(api, store, provider, monkeypatch):
    for key, value in {"BASE_URL": "https://test.invalid/v1/", "TIMEOUT_SECONDS": "9",
                       "TEMPERATURE": "0.25", "MODEL": "custom-model"}.items():
        monkeypatch.setenv("LLM_" + key, value)
    job = submit(api, text=TEXT + " 联系人：张三，手机：13987654321。https://test.invalid/private")
    another = submit(api, text=TEXT + " 另一个岗位")
    assert provider.call_count == 2
    call = provider.call_args_list[0]
    assert call.args[0] == "https://test.invalid/v1/chat/completions"
    assert call.kwargs["timeout"] == 9 and call.kwargs["trust_env"] is False
    assert call.kwargs["verify"] == certifi.where()
    assert call.kwargs["headers"] == {"Authorization": "Bearer test-key"}
    payload = call.kwargs["json"]
    assert payload["model"] == "custom-model" and payload["temperature"] == 0.25
    system, user = payload["messages"]
    assert system == provider.call_args.kwargs["json"]["messages"][0]
    assert all(k in system["content"] for k in ("v1.3-20261222", "eval.v2", "forbidden_claims", "L5"))
    assert all(k not in user["content"] for k in ("张三", "13987654321", "private", "test-key"))
    task = get_task(api, job)
    assert task["eval_status"] == "SCORED"
    assert task["result"]["schema_version"] == "eval.v2"
    assert task["result"]["dimensions"] == []
    assert task["track_a_score"] is task["track_b_score"] is task["result"]["score"] is None
    for key in ("track_a_score", "track_b_score", "track_a_decision", "track_b_decision", "matched_evidence_ids"):
        assert task[key] == task["result"][key]
    assert submit(api, **FEISHU, text=TEXT + " 另一个岗位")["task_id"] == another["task_id"]
    assert provider.call_count == 2
    card = feishu_worker.card_content(api.post("/internal/cards/claim").json())
    assert card["schema"] == "2.0"
    front = card["body"]["elements"][0]["content"]
    assert "**工作**：" in front and "**留意**：" not in front
    assert all(token not in str(card) for token in (
        "EV-", "命中证据", "client_token", "guardrail_audit", "short_reason", "test-key",
        "STRONG_APPLY", "APPLY", "REVIEW", "SKIP", "MATCHED", "PARTIAL_TRANSFERABLE",
        "EVIDENCE_MISSING", "HARD_GAP", "ai_workflow_architecture",
    ))
    action_row = next(el for el in card["body"]["elements"] if el["tag"] == "column_set")
    value = action_row["columns"][0]["elements"][0]["behaviors"][0]["value"]
    assert api.post(f"/api/v1/approvals/{value['approval_id']}/decide",
                    json={"decision": "approved", "decision_round": 1, "open_id": "ou_owner"}).status_code == 200
    state = store.get_job(another["job_id"])
    assert state["application_status"] == "待投递" and state["hr_feedback"] == ""
    tracking = f"/api/v1/jobs/{another['job_id']}/tracking"
    assert api.patch(tracking, json={"status": "approved"}).status_code == 422
    assert api.patch(tracking, json={"hr_feedback": "约周三沟通"}).json()["application_status"] == "待投递"
    item = api.post("/internal/table-writes/claim").json()
    client = Mock()
    create = client.bitable.v1.app_table_record.create
    create.return_value = CreateAppTableRecordResponse({"code": 0, "data": {"record": {"record_id": "rec1"}}})
    monkeypatch.setattr(feishu_worker, "ensure_bitable_fields", lambda *args: {})
    assert feishu_worker.write_bitable_record(client, "app", "table", item) == ("SENT", "rec1")
    fields = create.call_args.args[0].request_body.fields
    assert fields["投递进度"] == "待投递" and fields["HR与面试反馈"] == "约周三沟通"
    assert "EV-06(L2)" in fields["命中证据"]
    for track in "ab":
        assert fields[f"赛道{track.upper()}结论"] == task[f"track_{track}_decision"]
        assert "待复核" not in fields[f"赛道{track.upper()}结论"]


@pytest.mark.parametrize("failure", ["timeout", "http", "bad_json", "bad_envelope", "schema"])
def test_provider_errors_do_not_zero_or_retry(api, store, provider, failure):
    if failure == "timeout":
        provider.side_effect = httpx.ReadTimeout("do not log this")
    elif failure == "http":
        provider.return_value = httpx.Response(429, request=httpx.Request("POST", "https://example.org"))
    elif failure == "bad_json":
        provider.return_value = httpx.Response(200, request=httpx.Request("POST", "https://example.org"), text="oops")
    elif failure == "bad_envelope":
        provider.return_value = httpx.Response(200, request=httpx.Request("POST", "https://example.org"), json={"choices": []})
    else:
        provider.return_value = model_response('{"schema_version":"eval.v2","score":100}')
    job = submit(api)
    task = get_task(api, job)
    assert task["eval_status"] == matcher.TECH_ERROR and task["tech_error_reason"]
    assert task["result"]["primary_score"] is task["result"]["score"] is None
    assert task["track_a_score"] is task["track_b_score"] is None
    assert task["track_a_decision"] == task["track_b_decision"] == "TECH_REVIEW"
    assert submit(api)["task_id"] == job["task_id"]
    assert provider.call_count == 1 and "do not log" not in str(task)
    with store.transaction() as db:
        state = db.execute("SELECT status FROM step_executions WHERE step_key='llm'").fetchone()[0]
        assert state == ("UNKNOWN" if failure == "timeout" else "SETTLED")
        assert db.execute("SELECT balance FROM budget").fetchone()[0] == 99


def test_budget_recovery_reuse_and_zero_cost_rejections(api, store, provider, samples):
    with store.transaction(write=True) as db:
        db.execute("UPDATE budget SET balance=0")
    first = submit(api)
    assert "预算" in get_task(api, first)["tech_error_reason"]
    with store.transaction(write=True) as db:
        db.execute("UPDATE budget SET balance=1")
    rejected = get_task(api, submit(api, text=samples[8]["jd_text"]))
    assert rejected["eval_status"] == "HARD_REJECTED" and rejected["result"]["score"] is None
    provider.assert_not_called()
    second = submit(api)
    assert second["decision_round"] == 2 and get_task(api, second)["eval_status"] == "SCORED"
    assert not submit(api)["claimed"]
    assert provider.call_count == 1
    restarted = Store(store.path, store.allowed, call_limit=1)
    with restarted.transaction() as db:
        assert db.execute("SELECT balance FROM budget").fetchone()[0] == 0


def test_slow_model_does_not_hold_sqlite_or_block_feishu(api, store, provider):
    waiting, release = Event(), Event()

    def slow(*args, **kwargs):
        waiting.set()
        assert release.wait(5)
        return model_response()

    provider.side_effect = slow
    try:
        started = monotonic()
        job = submit(api, **FEISHU)
        assert waiting.wait(1) and monotonic() - started < 1.2
        assert job["status"] == "evaluating" and not job["approval_id"]
        with store.transaction(write=True, timeout=0.2) as db:
            assert db.execute("SELECT status FROM step_executions").fetchone()[0] == "RESERVED"
        assert not submit(api, **FEISHU)["claimed"]
    finally:
        release.set()
    deadline = monotonic() + 2
    while store.get_job(job["job_id"])["status"] == "evaluating":
        assert monotonic() < deadline
        sleep(0.01)
    assert provider.call_count == 1
    assert store.take_card()["eval_status"] == "SCORED" and not store.take_card()


def test_migrate_legacy_ledger_twice(tmp_path):
    path = tmp_path / "m1.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE jobs(job_id TEXT PRIMARY KEY, status TEXT, active_evaluation_id TEXT);
        CREATE TABLE evaluations(evaluation_id TEXT PRIMARY KEY, owner_id TEXT, job_id TEXT, jd_hash TEXT,
            profile_version TEXT, eval_config_version TEXT, status TEXT, lease_until REAL, attempt_no INTEGER, result TEXT);
        INSERT INTO jobs VALUES ('j', 'approved', 'a');
        INSERT INTO evaluations VALUES ('a','owner','j','hash','v1.0','manual-v1','completed',NULL,1,'{"score":null}');
    """)
    db.close()
    first = Store(path, frozenset())
    with first.transaction() as db:
        before = list(db.iterdump())
    again = Store(path, frozenset())
    with again.transaction() as db:
        assert list(db.iterdump()) == before
        assert db.execute("SELECT count(*) FROM table_sync_queue").fetchone()[0] == 0
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        row = db.execute("SELECT application_status,hr_feedback,salary FROM jobs").fetchone()
        assert tuple(row) == ("待投递", "", "")
    assert again.get_task("a")["result"] == {"score": None}


def test_m2_outbox_survives_migration_and_tracking_targets_latest_round(store):
    for i in (1, 2):
        job = store.submit(Submission(**JOB, reopen=True), config.profile_version())
        store.decide(job["approval_id"], i, "ou_owner", "approved")
        sent = store.take_table_write()
        assert store.table_write_receipt(sent["client_token"], "SENT", f"rec{i}")
    with store.transaction(write=True) as db:
        db.execute("DROP TABLE table_sync_queue")  # recreate the pre-M3 fixture
        original = list(db.iterdump())
    migrated = Store(store.path, store.allowed)
    with migrated.transaction() as db:
        after = list(db.iterdump())
        assert all(line in after for line in original)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    again = Store(store.path, store.allowed)
    with again.transaction() as db:
        assert list(db.iterdump()) == after
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    again.update_tracking(job["job_id"], "已投递", None)
    assert again.take_table_update()["record_id"] == "rec2"
    assert again.take_table_update() is None


def test_tracking_claim_lease_and_late_receipt(api, store):
    job = submit(api)
    path = f"/api/v1/jobs/{job['job_id']}/tracking"
    queue = "/internal/table-updates"
    store.decide(job["approval_id"], 1, "ou_owner", "approved")
    token = store.take_table_write()["client_token"]
    store.table_write_receipt(token, "SENT", None)
    api.patch(path, json={"hr_feedback": "第一次沟通"}).raise_for_status()
    assert api.post(queue + "/claim").json() is None
    assert store.table_write_receipt(token, "SENT", "rec1")
    api.patch(path, json={"application_status": "初面"}).raise_for_status()
    api.patch(path, json={"hr_feedback": "周二复试"}).raise_for_status()
    assert api.post(queue + "/claim", headers={"Authorization": ""}).status_code == 401
    assert not any(queue in p for p in api.get("/openapi.json").json()["paths"])
    with ThreadPoolExecutor(max_workers=5) as pool:
        claims = list(pool.map(lambda _: api.post(queue + "/claim").raise_for_status().json(), range(5)))
    [first] = filter(None, claims)
    assert first["hr_feedback"] == "第一次沟通"
    with store.transaction(write=True) as db:
        db.execute("UPDATE table_sync_queue SET started_at=0 WHERE status='SENDING'")
    assert api.post(queue + "/claim").json() is None
    with store.transaction() as db:
        assert [row[0] for row in db.execute("SELECT status FROM table_sync_queue ORDER BY rowid")] == [
            "UNKNOWN", "QUEUED"]
    receipt = f"{queue}/{first['client_token']}/receipt"
    ack = {"status": "SENT", "remote_id": "rec1"}
    assert api.post(receipt, json=ack, headers={"Authorization": ""}).status_code == 401
    assert api.post(receipt, json={"status": "QUEUED"}).status_code == 422
    assert api.post(receipt, json=ack).status_code == 200
    assert api.post(receipt, json=ack).status_code == 409
    second = api.post(queue + "/claim").json()
    assert second["application_status"] == "初面" and second["hr_feedback"] == "周二复试"
    assert first["client_token"] != second["client_token"]
    assert store.table_update_receipt(second["client_token"], "SENT", "wrong")
    assert not store.take_table_update()
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM table_sync_queue WHERE status='UNKNOWN'").fetchone()[0] == 1
        assert db.execute("SELECT balance FROM budget").fetchone()[0] == 100


def test_tracking_change_rolls_back_when_enqueue_fails(store):
    job = store.submit(Submission(**JOB), config.profile_version())
    store.decide(job["approval_id"], 1, "ou_owner", "approved")
    store.table_write_receipt(store.take_table_write()["client_token"], "SENT", "rec1")
    with store.transaction(write=True) as db:
        db.execute("""CREATE TRIGGER fail_sync BEFORE INSERT ON table_sync_queue
                      BEGIN SELECT RAISE(ABORT,'sync unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="sync unavailable"):
        store.update_tracking(job["job_id"], "初面", "周三")
    saved = store.get_job(job["job_id"])
    assert saved["application_status"] == "待投递" and saved["hr_feedback"] == ""


def test_calibration_live_through_loopback_and_cache(api, store, provider, monkeypatch, samples):
    monkeypatch.setattr(config, "API_URL", str(api.base_url))
    monkeypatch.setattr(config, "local_token", lambda: "local-test-token")
    first = calibration.report(samples, "live")
    assert "LLM 调用 7" in first and "技术错误 0" in first
    assert "LLM 调用 0" in calibration.report(samples, "live")
    assert provider.call_count == 7
    for call in provider.call_args_list:
        prompt = call.kwargs["json"]["messages"][1]["content"]
        assert not any(field in prompt for field in ("盲标", "是否必须看", "真实理由", "JD-0", "zhipin.com"))
    with store.transaction() as db:
        assert db.execute("SELECT balance FROM budget").fetchone()[0] == 93
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_blank_url_only_and_blind_metrics(monkeypatch, samples):
    blank = samples[9]
    items = [blank, {**blank, "fields": {"原始链接": "https://example.org/1"}},
             {**blank, "jd_text": "https://example.org/2\n"}]
    mocked = Mock(side_effect=AssertionError("no extraction for blank bodies"))
    with monkeypatch.context() as isolated:
        isolated.setattr(calibration, "mock_extraction", mocked)
        output = calibration.report(items, "mock")
    assert output.count("PENDING_CONTENT") == 3 and "LLM 调用 0" in output
    mocked.assert_not_called()
    labels = ["值得跟进", "不考虑", "值得跟进"]
    items = [{**s, "blind_labels": {"我的盲标结论": label}}
             for s, label in zip([samples[4], samples[4], samples[7]], labels, strict=True)]
    output = calibration.report(items, "mock")
    assert all(tag in output for tag in ("AGREEMENT", "FALSE_POSITIVE", "FALSE_NEGATIVE", "1/3 (33.3%)"))


def test_mock_cli(tmp_path, sample_file):
    # Exercise the actual entry point without overwriting a previous live report.
    import shutil
    root = config.ROOT
    shutil.copytree(root / "app", tmp_path / "app", ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "scripts").mkdir()
    shutil.copyfile(sample_file, tmp_path / sample_file.name)
    for relative in ["profile_facts.json", "scripts/run_calibration.py"]:
        shutil.copyfile(root / relative, tmp_path / relative)
    proc = subprocess.run([sys.executable, "scripts/run_calibration.py", "--mode", "mock"],
                          cwd=tmp_path, capture_output=True, check=True, text=True)
    assert proc.stdout == (tmp_path / "data/calibration_report_v1.md").read_text()
    assert "JD-10 | — | PENDING_CONTENT" in proc.stdout and "pending_content 1" in proc.stdout
    assert "LLM 调用 7" in proc.stdout and "预筛拒绝 2" in proc.stdout
    assert not (tmp_path / "data/hiregate.sqlite3").exists()


def test_live_markdown_fenced_json_and_certifi_verify(api, provider):
    raw = calibration.mock_extraction(TEXT, config.load_profile())
    provider.return_value = model_response(f"```json\n{raw}\n```")
    job = submit(api)
    task = get_task(api, job)
    assert task["eval_status"] == "SCORED"
    assert provider.call_count == 1
    assert provider.call_args.kwargs["verify"] == certifi.where()
    assert provider.call_args.kwargs["trust_env"] is False


def test_cached_badges_on_task_and_four_item_card(api, store, provider):
    job = submit(api)
    result = get_task(api, job)["result"]
    levels = {"EV-01": "L4", "EV-02": "L4", "EV-03": "L4", "EV-05": "L2", "EV-07": "L3", "EV-10": "L1"}
    result.update(matched_evidence_ids=list(levels), evidence_levels=levels)
    with store.transaction(write=True) as db:
        db.execute("UPDATE evaluations SET result=?,matched_evidence_ids=? WHERE evaluation_id=?",
                   (json.dumps(result), json.dumps(list(levels)), job["task_id"]))
    task = get_task(api, job)
    expected = ["EV-01", "EV-02", "EV-03", "EV-07", "EV-05"]
    assert task["matched_evidence_ids"] == task["result"]["matched_evidence_ids"] == expected
    submit(api, **FEISHU)
    item = store.take_card()
    assert item["evidence_badges"] == [f"{key}({levels[key]})" for key in expected]
    card = feishu_worker.card_content(item)
    assert "EV-" not in str(card) and "命中证据" not in str(card)
    provider.assert_called_once()


def test_startup_reconciles_expired_llm_once_and_keeps_hold(api, store, provider, monkeypatch):
    submission = Submission(**JOB)
    pending = []
    job = store.submit(submission, config.profile_version(), schedule=pending.append)
    assert len(pending) == 1
    with store.transaction(write=True) as db:
        db.execute("UPDATE evaluations SET lease_until=0 WHERE evaluation_id=?", (job["task_id"],))
    approvals = set()
    for limit in (None, 100):
        restarted = Store(store.path, store.allowed, call_limit=limit)
        recovered = restarted.get_job(job["job_id"])
        assert recovered["status"] == "pending_approval" and recovered["task_id"] == job["task_id"]
        assert recovered["approval_id"] and recovered["approval_status"] == "pending"
        assert recovered["decision_round"] == job["decision_round"] + 1
        approvals.add(recovered["approval_id"])
        task = get_task(api, job)
        assert task["status"] == "completed" and task["lease_until"] is None and task["attempt_no"] == 1
        assert task["eval_status"] == matcher.TECH_ERROR
        assert task["tech_error_reason"] == "服务中断，扣费状态待核对"
        assert task["track_a_score"] is task["track_b_score"] is None
        assert task["track_a_decision"] == task["track_b_decision"] == "TECH_REVIEW"
        result = task["result"]
        assert result["schema_version"] == "eval.v2" and result["score"] is result["primary_score"] is None
        for key in ("eval_status", "tech_error_reason", "track_a_score", "track_b_score",
                    "track_a_decision", "track_b_decision", "matched_evidence_ids"):
            assert task[key] == result[key]
        with restarted.transaction() as db:
            row = db.execute("SELECT status,reserved,actual_cost FROM step_executions WHERE step_key='llm'").fetchone()
            assert tuple(row) == ("UNKNOWN", 1, None)
            assert db.execute("SELECT balance FROM budget").fetchone()[0] == 99
    assert len(approvals) == 1
    monkeypatch.setattr(config, "API_URL", str(api.base_url))
    monkeypatch.setattr(config, "local_token", lambda: "local-test-token")
    assert calibration.live_result(Submission(**JOB), matcher.run_pre_filter(TEXT)) == (result, 0)
    provider.assert_not_called()


@pytest.mark.parametrize("change", ["UPDATE jobs SET active_evaluation_id=NULL", "UPDATE jobs SET status='rejected'"])
def test_startup_does_not_open_approval_for_inactive_or_decided_job(store, provider, change):
    job = store.submit(Submission(**JOB), config.profile_version(), schedule=lambda fn: None)
    with store.transaction(write=True) as db:
        db.execute("UPDATE evaluations SET lease_until=0")
        db.execute(change)
    before = store.get_job(job["job_id"])
    restarted = Store(store.path, store.allowed)
    assert restarted.get_task(job["task_id"])["eval_status"] == matcher.TECH_ERROR
    assert restarted.get_job(job["job_id"]) == before
    provider.assert_not_called()


@pytest.mark.parametrize("change", [
    None,
    "UPDATE evaluations SET attempt_no=attempt_no+1",
    "UPDATE evaluations SET status='superseded'",
    "UPDATE step_executions SET step_key='other'",
    "UPDATE step_executions SET status='SETTLED',actual_cost=1",
])
def test_startup_leaves_unrelated_attempts_untouched(store, provider, change):
    job = store.submit(Submission(**JOB), config.profile_version(), schedule=lambda fn: None)
    if change:
        with store.transaction(write=True) as db:
            db.execute("UPDATE evaluations SET lease_until=0")
            db.execute(change)
    before = store.get_task(job["task_id"])
    restarted = Store(store.path, store.allowed)
    assert restarted.get_task(job["task_id"]) == before
    with restarted.transaction() as db:
        assert db.execute("SELECT count(*) FROM step_executions WHERE status='UNKNOWN'").fetchone()[0] == 0
    provider.assert_not_called()


def test_n8n_returns_before_model_and_enqueues_once_for_first_allowed(api, store, provider, monkeypatch):
    monkeypatch.setattr(store, "allowed", frozenset({"ou_z", "ou_a"}))
    started, release = Event(), Event()

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return model_response()

    provider.side_effect = slow
    try:
        job = submit(api, channel="n8n", sender_open_id="ou_z")
        assert started.wait(1) and job["status"] == "evaluating" and not job["approval_id"]
        assert get_task(api, job)["status"] == "running"
        assert not submit(api, channel="n8n")["claimed"]
        assert store.take_card() is None
    finally:
        release.set()
    deadline = monotonic() + 2
    while store.get_task(job["task_id"])["status"] == "running":
        assert monotonic() < deadline
        sleep(0.01)
    assert submit(api, channel="n8n")["status"] == "pending_approval"
    card = store.take_card()
    assert card["recipient"] == "ou_a" and card["job_id"] == job["job_id"]
    assert store.take_card() is None
    provider.assert_called_once()


@pytest.mark.parametrize("decision,hard_gap,expected", [
    ("REVIEW", False, "REVIEW"),
    ("APPLY", False, "APPLY"),
    ("STRONG_APPLY", False, "STRONG_APPLY"),
    ("SKIP", False, "SKIP"),
    ("STRONG_APPLY", True, "SKIP"),
])
def test_n8n_card_filter_uses_v2_decision(store, provider, decision, hard_gap, expected):
    data = json.loads(calibration.mock_extraction(TEXT, config.load_profile()))
    data.update(decision=decision, hard_gap=hard_gap)
    provider.return_value = model_response(json.dumps(data, ensure_ascii=False))
    job = store.submit(Submission(**JOB, channel="n8n"), config.profile_version())
    task = store.get_task(job["task_id"])
    assert task["status"] == "completed"
    assert task["track_a_score"] is task["track_b_score"] is None
    assert (task["track_a_decision"], task["track_b_decision"]) == (expected, expected)
    if expected == "SKIP":
        assert job["status"] == "rejected" and not job["approval_id"]
        with store.transaction() as db:
            assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
    else:
        assert job["approval_status"] == "pending" and store.take_card()["approval_id"] == job["approval_id"]
    provider.assert_called_once()


def test_n8n_hard_reject_is_silent_even_on_reopen(api, store, provider):
    for reopen in (False, True):
        job = submit(api, channel="n8n", salary="8-11K", reopen=reopen)
        task = get_task(api, job)
        assert task["status"] == "completed" and task["eval_status"] == matcher.HARD_REJECTED
        assert job["decision_round"] == 0 and not job["approval_id"]
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
        assert db.execute("SELECT balance FROM budget").fetchone()[0] == 100
    provider.assert_not_called()


def test_feishu_can_review_n8n_skip_without_reopening_human_rejection(api, store):
    skipped = submit(api, channel="n8n", salary="8-11K")
    direct = submit(api, **FEISHU, salary="8-11K")
    assert direct["task_id"] == skipped["task_id"] and direct["approval_status"] == "pending"
    assert store.take_card()["approval_id"] == direct["approval_id"]
    assert store.decide(direct["approval_id"], direct["decision_round"], "ou_owner", "rejected")
    again = submit(api, **FEISHU, salary="8-11K")
    assert again["approval_status"] == "rejected" and store.take_card() is None


def test_n8n_tech_review_and_empty_allowlist(api, store, monkeypatch):
    job = submit(api, channel="n8n")
    assert job["approval_status"] == "pending" and store.take_card()["eval_status"] == matcher.TECH_ERROR
    monkeypatch.setattr(store, "allowed", frozenset())
    other = submit(api, channel="n8n", text=TEXT + "另一份岗位", sender_open_id="ou_owner")
    assert get_task(api, other)["eval_status"] == matcher.TECH_ERROR
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1


def test_store_take_card_passes_v2_fields_and_two_row_actions_to_card(store, provider):
    risk = "需核实日常驻场频率与研发边界"
    data = {
        "schema_version": "eval.v2",
        "decision": "STRONG_APPLY",
        "work_summary": "负责企业工作流需求调研与方案搭建",
        "watch_note": risk,
        "evidence_ids": ["EV-02", "EV-06"],
        "hard_gap": False,
    }
    provider.return_value = model_response(json.dumps(data, ensure_ascii=False))

    job = store.submit(
        Submission(
            **{**JOB, "company": "湖州云梯科技有限公司（100-499人，B轮）"},
            url="https://example.com/jobs/123",
            **FEISHU,
        ),
        config.profile_version(),
    )
    item = store.take_card()
    assert item["url"] == "https://example.com/jobs/123"
    assert item["location"] == "杭州"
    assert item["company"] == "湖州云梯科技有限公司（100-499人，B轮）"
    assert item["job_summary"] == "负责企业工作流需求调研与方案搭建"
    assert item["fit_summary"] == ""
    assert item["card_risk_line"] == risk
    assert item["pitch_angles"] == []
    assert item["dimensions"] == []
    assert item["track_a_score"] is item["track_b_score"] is None

    card = feishu_worker.card_content(item)
    assert card["header"]["title"]["content"] == "湖州云梯科技有限公司 · 应用工程师"
    front = card["body"]["elements"][0]["content"]
    assert front.splitlines() == [
        "**14-25K · 杭州 · 优先投**",
        "**工作**：负责企业工作流需求调研与方案搭建",
        "**留意**：需核实日常驻场频率与研发边界",
    ]
    assert all(token not in str(card) for token in ("面试提示", "切入点", "适配结论", "collapsible_panel", "EV-02"))
    assert [el["tag"] for el in card["body"]["elements"]] == ["markdown", "column_set", "button"]
    action_row = card["body"]["elements"][1]
    assert [col["elements"][0]["text"]["content"] for col in action_row["columns"]] == ["加入待投", "暂不考虑"]
    open_url_btn = card["body"]["elements"][2]
    assert open_url_btn["tag"] == "button" and open_url_btn["width"] == "fill" and open_url_btn["size"] == "small"
    assert open_url_btn["text"]["content"] == "查看原岗位"
    assert open_url_btn["behaviors"][0]["default_url"] == "https://example.com/jobs/123"

    # Decide returns sanitized URL for settled card, and take_table_write still succeeds when its query omits j.url
    decided = store.decide(item["approval_id"], 1, "ou_owner", "approved")
    assert decided["url"] == "https://example.com/jobs/123"
    settled = feishu_worker.settled_card_content(
        decided["job_id"], decided["decision_round"], decided["summary"], decided["decision"], url=decided["url"]
    )
    assert [el["tag"] for el in settled["body"]["elements"]] == ["markdown", "button"]
    assert settled["body"]["elements"][1]["text"]["content"] == "查看原岗位"
    assert settled["body"]["elements"][1]["behaviors"][0]["default_url"] == "https://example.com/jobs/123"

    table_item = store.take_table_write()
    assert table_item["url"] == "" and table_item["card_risk_line"] == risk
    assert feishu_worker._track(table_item, "a") == "STRONG_APPLY"

    # Empty watch_note end-to-end omits line 3 on the card.
    provider.return_value = model_response(json.dumps({**data, "watch_note": ""}, ensure_ascii=False))
    store.submit(Submission(**{**JOB, "text": TEXT + " 无额外风险。"}, **FEISHU), config.profile_version())
    clean_card = feishu_worker.card_content(store.take_card())
    assert clean_card["body"]["elements"][0]["content"].splitlines() == [
        "**14-25K · 杭州 · 优先投**",
        "**工作**：负责企业工作流需求调研与方案搭建",
    ]


def test_legacy_db_record_without_job_or_fit_summary_degrades_gracefully(store):
    legacy_jd = (
        "---\n"
        "公司名称：旧版公司\n"
        "职位名称：AI 交付顾问\n"
        "月薪：16-24K\n"
        "工作地点：杭州·西湖\n"
        "负责企业级 AI 工作流搭建与客户上线验收，熟悉 Python 和接口集成。"
        "联系人：王经理，手机：13987654321，邮箱：hr@example.org。\n"
    )
    job = store.submit(
        Submission(company="", title="", location="", salary="", text=legacy_jd, **FEISHU),
        config.profile_version(),
    )
    # Overwrite evaluations.result with a legacy eval.v1 JSON lacking job_summary and fit_summary.
    legacy_result = {
        "schema_version": "eval.v1",
        "eval_status": "SCORED",
        "salary": "16-24K",
        "track_a_score": 76,
        "track_a_decision": "APPLY",
        "track_b_score": 82,
        "track_b_decision": "STRONG_APPLY",
        "matched_evidence_ids": ["EV-02"],
        "evidence_levels": {"EV-02": "L4"},
        "dimensions": [
            {"dim_key": "ai_workflow_architecture", "jd_priority": "MUST", "evidence_status": "MATCHED",
             "dim_score": 88, "evidence_ids": ["EV-02"], "matched_max_level": "L4",
             "short_reason": "负责企业级 AI 工作流搭建", "gap_or_risk": ""},
        ],
        "overall": {
            "card_risk_line": "需核实客户驻场交付周期",
            "pitch_angles": ["突出企业工作流交付案例"],
        },
    }
    with store.transaction(write=True) as db:
        db.execute(
            "UPDATE evaluations SET result=?, eval_status='SCORED', track_a_score=76, track_b_score=82, "
            "track_a_decision='APPLY', track_b_decision='STRONG_APPLY' WHERE evaluation_id=?",
            (json.dumps(legacy_result, ensure_ascii=False), job["task_id"]),
        )

    item = store.take_card()
    assert item["location"] == "杭州·西湖"
    assert item["fit_summary"] == ""
    assert isinstance(item["job_summary"], str) and 0 < len(item["job_summary"]) <= 140
    assert "负责企业级 AI 工作流搭建" in item["job_summary"]
    assert all(meta not in item["job_summary"] for meta in ("旧版公司", "王经理", "13987654321", "hr@example.org"))

    card = feishu_worker.card_content(item)
    assert card["header"]["title"]["content"] == "旧版公司 · AI 交付顾问"
    front = card["body"]["elements"][0]["content"]
    assert front.splitlines()[0] == "**16-24K · 杭州·西湖 · 优先投**"
    assert "**工作**：负责企业级 AI 工作流搭建与客户上线验收" in front
    assert "**适配结论**" not in front
    assert "**留意**：需核实客户驻场交付周期" in front
    assert feishu_worker._track(item, "a") == "APPLY(76)"
    assert feishu_worker._track(item, "b") == "STRONG_APPLY(82)"
    serialized = json.dumps(card, ensure_ascii=False)
    assert all(secret not in serialized for secret in ("王经理", "13987654321", "hr@example.org", "EV-02"))
