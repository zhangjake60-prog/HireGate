import json
import os
from time import monotonic
from unittest.mock import Mock

import certifi
import lark_oapi as lark
import pytest
from lark_oapi.api.bitable.v1 import (
    CreateAppTableFieldResponse,
    CreateAppTableRecordResponse,
    ListAppTableFieldResponse,
    UpdateAppTableRecordResponse,
)
from lark_oapi.api.im.v1 import CreateMessageResponse, ReplyMessageResponse

from app.feishu_worker import (
    BITABLE_REQUIRED_FIELDS,
    NON_TEXT_REPLY,
    PENDING_CONTENT_REPLY,
    Worker,
    configure_direct,
    update_bitable_record,
)

TEXT = "杭州 AI 应用开发，负责工作流和客服助手，要求有 Python 经验。联系人张三，电话 13000000000。"


def dispatch(handler, event_type, event):
    data = {"schema": "2.0", "header": {"event_type": event_type, "tenant_key": "test"}, "event": event}
    return handler._do_without_validation(json.dumps(data).encode())


def message(handler, chat="p2p", user="ou_owner", msg_type="text", text=TEXT, mid="om_in"):
    return dispatch(handler, "im.message.receive_v1", {
        "sender": {"sender_type": "user", "sender_id": {"open_id": user}},
        "message": {"message_type": msg_type, "message_id": mid, "chat_type": chat,
                    "content": json.dumps({"text": text})},
    })


def callback(handler, value, user="ou_owner"):
    return dispatch(handler, "card.action.trigger", {
        "operator": {"open_id": user}, "action": {"tag": "button", "value": value},
    })


def test_sdk_to_http_and_back(api, store):
    feishu = Mock()
    create = feishu.im.v1.message.create
    create.return_value = CreateMessageResponse({"code": 0, "data": {"message_id": "om_out"}})
    feishu.im.v1.message.reply.return_value = ReplyMessageResponse({"code": 0, "data": {"message_id": "om_rep"}})
    worker = Worker(api, feishu, store.allowed)
    handler = worker.handler()
    message(handler, chat="group")
    message(handler, user="ou_stranger")
    message(handler, msg_type="image")
    assert not worker.dispatch_one()
    message(handler)
    message(handler)
    message(handler, mid="om_repeat_body")
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM inbound_messages").fetchone()[0] == 2
        key = db.execute("SELECT uuid FROM outbox WHERE status='QUEUED'").fetchone()[0]
    assert worker.dispatch_one() and not worker.dispatch_one()
    create.assert_called_once()
    request = create.call_args.args[0]
    body = request.request_body
    assert body.uuid == key and body.msg_type == "interactive" and body.receive_id == "ou_owner"
    assert request.receive_id_type == "open_id"
    assert all(x not in body.content for x in ("张三", "13000000000", "ou_owner"))
    assert "杭州 AI 应用开发" in body.content
    card_json = json.loads(body.content)
    assert card_json["schema"] == "2.0" and "elements" not in card_json
    action_row = next(el for el in card_json["body"]["elements"] if el["tag"] == "column_set")
    buttons = [col["elements"][0] for col in action_row["columns"]]
    assert [b["text"]["content"] for b in buttons] == ["加入待投", "暂不考虑"]
    value = buttons[0]["behaviors"][0]["value"]
    assert value["decision_round"] == 1
    assert callback(handler, {**value, "open_id": "ou_owner"}, "ou_stranger").toast.type == "error"
    assert callback(handler, {**value, "decision_round": 2}).toast.type == "warning"
    with store.transaction(write=True) as db:
        assert db.execute("SELECT remote_id FROM outbox WHERE uuid=?", (key,)).fetchone()[0] == "om_out"
        started = monotonic()
        assert callback(handler, value).toast.type == "error"
        busy = monotonic() - started
        assert busy < 3
    started = monotonic()
    reply = callback(handler, value)
    normal = monotonic() - started
    marshaled = json.loads(lark.JSON.marshal(reply))
    assert normal < 3 and marshaled["toast"]["type"] == "success"
    assert marshaled["card"]["type"] == "raw"
    settled = marshaled["card"]["data"]
    assert settled["schema"] == "2.0" and "elements" not in settled
    assert "已加入待投" == settled["header"]["title"]["content"]
    assert all(el.get("tag") not in ("action", "column_set") for el in settled["body"]["elements"])
    assert callback(handler, buttons[1]["behaviors"][0]["value"]).toast.type == "warning"
    print(f"SDK -> HTTP -> SQLite: callback={normal*1000:.1f}ms db_busy={busy*1000:.1f}ms")


def test_send_timeout_and_crash(api, store):
    feishu = Mock()
    create = feishu.im.v1.message.create
    create.side_effect = TimeoutError()
    worker = Worker(api, feishu, store.allowed)
    handler = worker.handler()
    message(handler)
    assert worker.dispatch_one()
    message(handler, mid="om_after_timeout")
    assert not worker.dispatch_one()
    create.assert_called_once()
    message(handler, mid="om_crash", text=TEXT + "新岗位")
    assert api.post("/internal/cards/claim").json()["uuid"]
    with store.transaction(write=True) as db:
        db.execute("UPDATE outbox SET started_at=0 WHERE status='SENDING'")
    assert not worker.dispatch_one()
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM outbox WHERE status='UNKNOWN'").fetchone()[0] == 2


def test_worker_forces_direct(monkeypatch):
    for name in ("http_proxy", "HTTPS_PROXY", "all_proxy", "Ws_Proxy", "WSS_PROXY",
                 "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        monkeypatch.setenv(name, "bad")
    configure_direct()
    assert not any(k.lower() in {"http_proxy", "https_proxy", "all_proxy", "ws_proxy", "wss_proxy"}
                   for k in os.environ)
    assert os.environ["no_proxy"] == os.environ["NO_PROXY"] == "*"
    assert os.environ["SSL_CERT_FILE"] == os.environ["REQUESTS_CA_BUNDLE"] == certifi.where()


def test_non_text_reply_and_dedup(api, store):
    feishu = Mock()
    reply = feishu.im.v1.message.reply
    reply.return_value = ReplyMessageResponse({"code": 0, "data": {"message_id": "om_rep"}})
    worker = Worker(api, feishu, store.allowed)
    handler = worker.handler()

    # Ignored: group chat & non-allowlisted user
    message(handler, chat="group", msg_type="image", mid="om_grp_img")
    message(handler, user="ou_stranger", msg_type="file", mid="om_str_file")
    assert reply.call_count == 0

    # Allowed P2P non-text messages (image, post, file) reply cleanly without crashing
    message(handler, msg_type="image", mid="om_img_1")
    message(handler, msg_type="image", mid="om_img_1")  # duplicate message_id -> no duplicate reply
    message(handler, msg_type="post", mid="om_post_1")
    message(handler, msg_type="file", mid="om_file_1")
    assert reply.call_count == 3
    for call in reply.call_args_list:
        req = call.args[0]
        assert req.request_body.msg_type == "text"
        assert json.loads(req.request_body.content)["text"] == NON_TEXT_REPLY
        assert req.request_body.uuid
    assert not worker.dispatch_one()
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_pending_content_reply_and_duplicate_message_no_resend(api, store):
    feishu = Mock()
    reply = feishu.im.v1.message.reply
    create = feishu.im.v1.message.create
    reply.return_value = ReplyMessageResponse({"code": 0, "data": {"message_id": "om_rep"}})
    create.return_value = CreateMessageResponse({"code": 0, "data": {"message_id": "om_card"}})
    worker = Worker(api, feishu, store.allowed)
    handler = worker.handler()

    # 5-char incomplete text -> pending_content receipt once; duplicate message_id silent
    message(handler, text="测一下岗位", mid="om_short_1")
    message(handler, text="测一下岗位", mid="om_short_1")
    # URL-only text -> pending_content receipt once; duplicate message_id silent
    message(handler, text="https://example.org/jobs/42", mid="om_url_1")
    message(handler, text="https://example.org/jobs/42", mid="om_url_1")

    assert reply.call_count == 2
    assert [call.args[0].message_id for call in reply.call_args_list] == ["om_short_1", "om_url_1"]
    for call in reply.call_args_list:
        assert json.loads(call.args[0].request_body.content)["text"] == PENDING_CONTENT_REPLY
    assert not worker.dispatch_one()
    create.assert_not_called()
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs WHERE status='pending_content'").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM evaluations").fetchone()[0] == 0

    # Complete JD with duplicate message_id -> only 1 card, no extra reply
    message(handler, text=TEXT, mid="om_full_1")
    message(handler, text=TEXT, mid="om_full_1")
    assert worker.dispatch_one() and not worker.dispatch_one()
    create.assert_called_once()
    assert reply.call_count == 2


def test_card_summary_desensitized_and_in_place_update(api, store):
    feishu = Mock()
    create = feishu.im.v1.message.create
    create.return_value = CreateMessageResponse({"code": 0, "data": {"message_id": "om_card_s"}})
    worker = Worker(api, feishu, store.allowed)
    handler = worker.handler()

    long_jd = (
        "AI 解决方案工程师（杭州·滨江）\n"
        "负责企业级工作流与微信小程序开发集成，要求熟悉 Python、HTTP API 及客户交付验收，"
        "有复杂项目落地与多部门协同推进经验优先，需要独立编写方案文档并跟进客户上线。"
        "联系人：王经理，手机：13987654321，微信：hr_wx9988，投递邮箱：hr@secret.com，内部ID ou_leak999。"
    )
    message(handler, text=long_jd, mid="om_long_1")
    assert worker.dispatch_one()
    card_json = json.loads(create.call_args.args[0].request_body.content)
    assert card_json["schema"] == "2.0"
    assert card_json["header"]["title"]["content"] == "AI 解决方案工程师（杭州·滨江）"
    div_text = card_json["body"]["elements"][0]["content"]
    lines = div_text.splitlines()
    assert lines[0] == "**杭州·滨江 · 评估异常**"
    work_line = next(line for line in lines if line.startswith("**工作**："))
    work_summary = work_line.removeprefix("**工作**：")
    assert len(work_summary) <= 34
    assert "AI 解决方案工程师" not in work_summary and "微信小程序开发集成" in work_summary
    assert "**适配结论**" not in div_text
    serialized = json.dumps(card_json, ensure_ascii=False)
    assert all(secret not in serialized for secret in ("王经理", "13987654321", "hr_wx9988", "hr@secret.com", "ou_leak999"))
    assert len(lines) == 3 and lines[-1].startswith("**原因**：")
    assert [el["tag"] for el in card_json["body"]["elements"]] == ["markdown", "collapsible_panel", "column_set"]
    panel = card_json["body"]["elements"][1]
    assert panel["expanded"] is False
    panel_content = panel["elements"][0]["content"]
    assert "**工作**：负责企业级工作流与微信小程序开发集成" in panel_content
    assert "需要独立编写方案文档并跟进客户上线" in panel_content
    assert all(secret not in panel_content for secret in ("王经理", "13987654321", "hr_wx9988", "hr@secret.com", "ou_leak999"))
    assert card_json["config"]["update_multi"] is True

    # Click rejected button and confirm in-place settled card
    action_row = next(el for el in card_json["body"]["elements"] if el["tag"] == "column_set")
    reject_val = action_row["columns"][1]["elements"][0]["behaviors"][0]["value"]
    resp = callback(handler, reject_val)
    marshaled = json.loads(lark.JSON.marshal(resp))
    assert marshaled["toast"] == {"type": "success", "content": "已记录「暂不考虑」"}
    updated = marshaled["card"]["data"]
    assert updated["schema"] == "2.0" and "elements" not in updated
    assert updated["header"]["title"]["content"] == "暂不考虑"
    assert updated["header"]["template"] == "grey"
    assert [el["tag"] for el in updated["body"]["elements"]] == ["markdown"]
    updated_text = updated["body"]["elements"][0]["content"]
    assert "AI 解决方案工程师" in updated_text and "已锁定" not in updated_text
    assert all(secret not in updated_text for secret in ("王经理", "13987654321", "hr_wx9988", "hr@secret.com", "ou_leak999"))


def test_bitable_field_auto_create_and_client_token_write(api, store):
    feishu = Mock()
    feishu.im.v1.message.create.return_value = CreateMessageResponse({"code": 0, "data": {"message_id": "om_c1"}})
    feishu.bitable.v1.app_table_field.list.return_value = ListAppTableFieldResponse({
        "code": 0,
        "data": {"has_more": False, "items": [{"field_name": "文本", "type": 1, "is_primary": True}]},
    })
    feishu.bitable.v1.app_table_field.create.return_value = CreateAppTableFieldResponse({
        "code": 0, "data": {"field": {"field_id": "fld_new", "type": 1}},
    })
    feishu.bitable.v1.app_table_record.create.return_value = CreateAppTableRecordResponse({
        "code": 0, "data": {"record": {"record_id": "rec_bitable_001"}},
    })

    worker = Worker(api, feishu, store.allowed, bitable=("app_token_x", "tbl_id_y"))
    handler = worker.handler()
    message(handler, text=TEXT, mid="om_bt_1")
    assert worker.dispatch_one()  # sends approval card

    card_json = json.loads(feishu.im.v1.message.create.call_args.args[0].request_body.content)
    action_row = next(el for el in card_json["body"]["elements"] if el["tag"] == "column_set")
    approve_val = action_row["columns"][0]["elements"][0]["behaviors"][0]["value"]
    assert callback(handler, approve_val).toast.type == "success"

    with store.transaction() as db:
        queued = db.execute(
            "SELECT client_token, status FROM outbox WHERE kind='write_table'"
        ).fetchone()
        assert queued["status"] == "QUEUED" and queued["client_token"]
        client_token = queued["client_token"]

    assert worker.dispatch_one()  # executes Bitable write_table
    assert not worker.dispatch_one()  # queue drained

    # Checked existing columns and auto-created the missing text columns
    list_req = feishu.bitable.v1.app_table_field.list.call_args.args[0]
    assert list_req.app_token == "app_token_x" and list_req.table_id == "tbl_id_y"
    created_fields = [
        (call.args[0].request_body.field_name, call.args[0].request_body.type)
        for call in feishu.bitable.v1.app_table_field.create.call_args_list
    ]
    assert created_fields == [(name, 1) for name in BITABLE_REQUIRED_FIELDS]

    # Created record with persisted client_token and desensitized fields
    rec_req = feishu.bitable.v1.app_table_record.create.call_args.args[0]
    assert rec_req.app_token == "app_token_x" and rec_req.table_id == "tbl_id_y"
    assert rec_req.client_token == client_token
    fields = rec_req.request_body.fields
    assert set(fields) == set(BITABLE_REQUIRED_FIELDS)
    assert fields["审批结论"] == "加入待投" and fields["审批轮次"] == "1"
    assert fields["赛道A结论"] == "TECH_REVIEW" and fields["赛道B结论"] == "TECH_REVIEW"
    assert "待复核" not in fields["赛道A结论"] and "待复核" not in fields["赛道B结论"]
    assert "杭州 AI 应用开发" in fields["岗位摘要"]
    assert "张三" not in fields["岗位摘要"] and "13000000000" not in fields["岗位摘要"]
    assert fields["决策时间"]

    with store.transaction() as db:
        row = db.execute(
            "SELECT status, remote_id, client_token FROM outbox WHERE kind='write_table'"
        ).fetchone()
        assert (row["status"], row["remote_id"], row["client_token"]) == ("SENT", "rec_bitable_001", client_token)


def test_bitable_write_timeout_marks_unknown_and_no_auto_replay(api, store):
    feishu = Mock()
    feishu.im.v1.message.create.return_value = CreateMessageResponse({"code": 0, "data": {"message_id": "om_c2"}})
    feishu.bitable.v1.app_table_field.list.return_value = ListAppTableFieldResponse({
        "code": 0,
        "data": {
            "has_more": False,
            "items": [{"field_name": name, "type": 1} for name in BITABLE_REQUIRED_FIELDS],
        },
    })
    feishu.bitable.v1.app_table_record.create.side_effect = TimeoutError()

    worker = Worker(api, feishu, store.allowed, bitable=("app_token_x", "tbl_id_y"))
    handler = worker.handler()
    message(handler, text=TEXT, mid="om_bt_timeout")
    assert worker.dispatch_one()
    card_json = json.loads(feishu.im.v1.message.create.call_args.args[0].request_body.content)
    action_row = next(el for el in card_json["body"]["elements"] if el["tag"] == "column_set")
    assert callback(handler, action_row["columns"][0]["elements"][0]["behaviors"][0]["value"]).toast.type == "success"

    assert worker.dispatch_one()
    feishu.bitable.v1.app_table_field.create.assert_not_called()
    feishu.bitable.v1.app_table_record.create.assert_called_once()
    assert not worker.dispatch_one()
    feishu.bitable.v1.app_table_record.create.assert_called_once()
    with store.transaction() as db:
        row = db.execute(
            "SELECT status, remote_id, client_token FROM outbox WHERE kind='write_table'"
        ).fetchone()
        assert row["status"] == "UNKNOWN" and row["remote_id"] is None and row["client_token"]


@pytest.fixture
def synced_job(api):
    job = api.post("/api/v1/jobs/submit", json={"text": TEXT}).raise_for_status().json()
    api.post(f"/api/v1/approvals/{job['approval_id']}/decide", json={
        "decision": "approved", "decision_round": 1, "open_id": "ou_owner",
    }).raise_for_status()
    path = f"/api/v1/jobs/{job['job_id']}/tracking"
    api.patch(path, json={"hr_feedback": "下周沟通"}).raise_for_status()
    assert api.post("/internal/table-updates/claim").json() is None
    create = api.post("/internal/table-writes/claim").json()
    assert create["hr_feedback"] == "下周沟通"
    api.post(f"/internal/table-writes/{create['client_token']}/receipt",
             json={"status": "SENT", "remote_id": "rec123"}).raise_for_status()
    return path


def bitable_client(columns=BITABLE_REQUIRED_FIELDS):
    client = Mock()
    fields = client.bitable.v1.app_table_field
    fields.list.return_value = ListAppTableFieldResponse({
        "code": 0, "data": {"has_more": False, "items": [{"field_name": name, "type": 1} for name in columns]},
    })
    fields.create.return_value = CreateAppTableFieldResponse({"code": 0})
    return client


def test_incremental_tracking_updates_only_two_clean_fields(api, store, synced_job):
    patch = {"application_status": "一面 13000000000", "hr_feedback": "周五面试 https://example.org hr@example.org"}
    for _ in range(2):
        assert api.patch(synced_job, json=patch).raise_for_status().json()["hr_feedback"] == patch["hr_feedback"]
    with store.transaction() as db:
        [queued] = db.execute("SELECT * FROM table_sync_queue")
        assert queued["status"] == "QUEUED" and queued["record_id"] == "rec123"
        original = tuple(db.execute("SELECT * FROM outbox").fetchone())
    feishu = bitable_client(BITABLE_REQUIRED_FIELDS[:5])
    fields = feishu.bitable.v1.app_table_field
    update = feishu.bitable.v1.app_table_record.update
    update.return_value = UpdateAppTableRecordResponse({"code": 0, "data": {"record": {"record_id": "rec123"}}})
    assert not Worker(api, feishu, store.allowed).dispatch_table_update()
    worker = Worker(api, feishu, store.allowed, bitable=("app", "tbl"))
    assert worker.dispatch_one() and not worker.dispatch_table_update()
    update.assert_called_once()
    req = update.call_args.args[0]
    assert (req.app_token, req.table_id, req.record_id) == ("app", "tbl", "rec123")
    assert req.client_token == queued["client_token"]
    assert req.request_body.fields == {"投递进度": "一面", "HR与面试反馈": "周五面试"}
    feishu.bitable.v1.app_table_record.create.assert_not_called()
    fields.list.assert_called_once()
    assert [call.args[0].request_body.field_name for call in fields.create.call_args_list] == [
        "赛道A结论", "赛道B结论", "命中证据", "投递进度", "HR与面试反馈"]
    assert feishu.bitable.v1.method_calls[-1][0] == "app_table_record.update"
    with store.transaction() as db:
        assert db.execute("SELECT status FROM table_sync_queue").fetchone()[0] == "SENT"
        assert tuple(db.execute("SELECT * FROM outbox").fetchone()) == original
    api.patch(synced_job, json={"hr_feedback": ""}).raise_for_status()
    assert worker.dispatch_table_update()
    fields.list.assert_called_once()
    assert fields.create.call_count == 5
    assert update.call_args.args[0].request_body.fields == {"投递进度": "一面", "HR与面试反馈": ""}
    assert update.call_args.args[0].client_token != req.client_token


def test_bitable_update_checks_each_target_and_does_not_cache_column_failure():
    client = bitable_client(BITABLE_REQUIRED_FIELDS[:-1])
    fields = client.bitable.v1.app_table_field
    fields.create.return_value = CreateAppTableFieldResponse({"code": 125})
    update = client.bitable.v1.app_table_record.update
    update.return_value = UpdateAppTableRecordResponse({"code": 0, "data": {"record": {"record_id": "rec123"}}})
    item = {"record_id": "rec123", "client_token": "one"}
    assert update_bitable_record(client, "app", "tbl", item) == ("FAILED", None)
    update.assert_not_called()
    fields.create.return_value = CreateAppTableFieldResponse({"code": 0})
    assert update_bitable_record(client, "app", "tbl", {**item, "client_token": "two"}) == ("SENT", "rec123")
    for app, table in (("app", "other"), ("other", "tbl")):
        assert update_bitable_record(client, app, table, {**item, "client_token": app + table}) == ("SENT", "rec123")
    assert [(call.args[0].app_token, call.args[0].table_id) for call in fields.list.call_args_list] == [
        ("app", "tbl"), ("app", "tbl"), ("app", "other"), ("other", "tbl")]


@pytest.mark.parametrize("outcome,expected", [
    (TimeoutError(), "UNKNOWN"), ({"code": 0}, "UNKNOWN"),
    ({"code": 0, "data": {"record": {"record_id": "other"}}}, "UNKNOWN"), ({"code": 125}, "FAILED"),
])
def test_table_update_never_replays_ambiguous_or_failed_send(api, store, synced_job, outcome, expected):
    api.patch(synced_job, json={"application_status": "已投递"}).raise_for_status()
    feishu = bitable_client()
    update = feishu.bitable.v1.app_table_record.update
    if isinstance(outcome, Exception):
        update.side_effect = outcome
    else:
        update.return_value = UpdateAppTableRecordResponse(outcome)
    worker = Worker(api, feishu, store.allowed, bitable=("app", "tbl"))
    assert worker.dispatch_table_update() and not worker.dispatch_one()
    update.assert_called_once()
    with store.transaction() as db:
        assert tuple(db.execute("SELECT status,record_id FROM table_sync_queue").fetchone()) == (expected, "rec123")


def test_idle_worker_polls_after_two_seconds():
    worker = Worker(Mock(), Mock(), set())
    worker.dispatch_one = Mock(return_value=False)
    worker.wake.wait = Mock(side_effect=StopIteration)
    with pytest.raises(StopIteration):
        worker.dispatch_loop()
    worker.wake.wait.assert_called_once_with(2)


def _base_card_item(**overrides):
    item = {
        "job_id": "1234567890abcdef1234567890abcdef",
        "approval_id": "abcdef1234567890abcdef1234567890",
        "decision_round": 2,
        "company": "示例科技",
        "title": "Agent 应用工程师",
        "location": "杭州",
        "salary": "18-28K",
        "summary": "Agent 应用工程师 · 示例科技 · 杭州",
        "eval_status": "SCORED",
        "track_a_score": 74,
        "track_a_decision": "APPLY",
        "track_b_score": 86,
        "track_b_decision": "STRONG_APPLY",
        "card_risk_line": "需进一步确认企业级工作流并发量与交付驻场比例要求",
        "evidence_badges": ["EV-02(L4)", "EV-06(L2)"],
        "matched_evidence_ids": ["EV-02", "EV-06"],
    }
    item.update(overrides)
    return item


@pytest.mark.parametrize("overrides,expected_line,expected_template", [
    (
        {"track_b_decision": "STRONG_APPLY", "track_b_score": 88, "track_a_decision": "APPLY", "track_a_score": 71},
        "**18-28K · 杭州 · 优先投**",
        "green",
    ),
    (
        {"track_b_decision": "SKIP", "track_b_score": 40, "track_a_decision": "APPLY", "track_a_score": 68},
        "**18-28K · 杭州 · 建议投**",
        "blue",
    ),
    (
        {"track_b_decision": "REVIEW", "track_b_score": 58, "track_a_decision": "SKIP", "track_a_score": 41},
        "**18-28K · 杭州 · 待核实**",
        "orange",
    ),
    (
        {"eval_status": "HARD_REJECTED", "track_b_decision": "SKIP", "track_b_score": None,
         "track_a_decision": "SKIP", "track_a_score": None},
        "**18-28K · 杭州 · 建议跳过**",
        "grey",
    ),
    (
        {"eval_status": "NEEDS_REVIEW_TECH_ERROR", "track_b_decision": "TECH_REVIEW", "track_b_score": None,
         "track_a_decision": "TECH_REVIEW", "track_a_score": None, "tech_error_reason": "上游限流"},
        "**18-28K · 杭州 · 评估异常**",
        "orange",
    ),
])
def test_card_decision_labels_and_templates(overrides, expected_line, expected_template):
    from app.feishu_worker import card_content

    card = card_content(_base_card_item(**overrides))
    assert card["schema"] == "2.0" and "elements" not in card
    assert card["header"]["template"] == expected_template
    assert card["header"]["title"]["content"] == "示例科技 · Agent 应用工程师"
    front = card["body"]["elements"][0]["content"]
    assert front.splitlines()[0] == expected_line
    assert all(el.get("tag") != "collapsible_panel" for el in card["body"]["elements"])


@pytest.mark.parametrize("salary,location,expected_bar", [
    ("18-28K", "杭州", "**18-28K · 杭州 · 优先投**"),
    ("18-28K", "", "**18-28K · 优先投**"),
    ("", "杭州", "**杭州 · 优先投**"),
    ("", "", "**优先投**"),
    (None, None, "**优先投**"),
])
def test_card_key_info_bar_omits_empty_salary_and_location(salary, location, expected_bar):
    from app.feishu_worker import card_content

    card = card_content(_base_card_item(salary=salary, location=location))
    first_line = card["body"]["elements"][0]["content"].splitlines()[0]
    assert first_line == expected_bar
    assert "薪资未披露" not in json.dumps(card, ensure_ascii=False)
    assert "· ·" not in first_line and not first_line.startswith("**·") and not first_line.endswith("·**")


def test_card_only_shows_top_duty_and_one_risk_without_pitch_or_scores():
    from app.feishu_worker import card_content

    long_risk = (
        "岗位描述要求具备跨系统工作流编排与线上稳定性排查经验，"
        "同时需要独立对接业务团队完成从需求拆解到验收上线的完整交付周期，"
        "且需在面试中进一步核实驻场支持频率、多系统联调权责边界以及跨团队研发分工范围和值班机制。"
    )
    assert len(long_risk) > 100
    long_reason = "要求独立主导企业级多智能体工作流编排、上下文管理与外部工具集成调试并且有高并发稳定性保障经验"
    long_gap = "缺乏超大规模并发调优与多区域驻场交付项目实战经验需要在面试中进一步核实具体占比与支持方式"
    assert len(long_reason) > 40 and len(long_gap) > 40

    item = _base_card_item(
        card_risk_line="",
        overall={
            "job_summary": [
                "负责企业级 Agent 工作流编排与工具集成",
                "对接客户推进需求拆解与验收上线",
                "维护 Python 接口与自动化回归测试",
                "第四条超出上限不应渲染",
            ],
            "fit_summary": "工作流编排与 B 端交付验收高度契合，工程栈具备良好迁移基础",
            "card_risk_line": long_risk,
            "pitch_angles": [
                "突出多步骤 Agent 工作流编排与异常重试落地经验并且展示复杂任务拆解和工具调用监控闭环",
                "展示 B 端客户需求拆解与上线验收闭环案例并且补充需求变更控制和阶段性交付复盘方法",
                "补充 Python API 集成与接口联调自动化测试实战并且量化回归用例覆盖率与线上故障定位效率",
                "第四条提示不应出现",
                "第五条提示不应出现",
                "第六条提示不应出现",
            ],
        },
        dimensions=[
            {"dim_key": "role_constraints_fit", "jd_priority": "MUST", "evidence_status": "HARD_GAP",
             "dim_score": 15, "evidence_ids": ["EV-99"], "matched_max_level": "L0",
             "short_reason": "要求驻场支持", "gap_or_risk": long_gap},
            {"dim_key": "ai_workflow_architecture", "jd_priority": "MUST", "evidence_status": "MATCHED",
             "dim_score": 92, "evidence_ids": ["EV-02"], "matched_max_level": "L4",
             "short_reason": long_reason, "gap_or_risk": ""},
            {"dim_key": "engineering_stack_fit", "jd_priority": "PREFERRED", "evidence_status": "PARTIAL_TRANSFERABLE",
             "dim_score": 70, "evidence_ids": ["EV-06"], "matched_max_level": "L2",
             "short_reason": "熟悉 Python 与 HTTP API", "gap_or_risk": "高并发调优经验较少"},
            {"dim_key": "delivery_qa_iteration", "jd_priority": "MUST", "evidence_status": "MATCHED",
             "dim_score": 85, "evidence_ids": ["EV-03"], "matched_max_level": "L4",
             "short_reason": "独立推进交付验收", "gap_or_risk": ""},
            {"dim_key": "domain_business_transfer", "jd_priority": "NOT_MENTIONED", "evidence_status": "EVIDENCE_MISSING",
             "dim_score": 45, "evidence_ids": [], "matched_max_level": None,
             "short_reason": "涉及行业知识库搭建", "gap_or_risk": "垂直行业术语需补充"},
        ],
    )
    card = card_content(item)
    elements = card["body"]["elements"]
    front = elements[0]["content"]
    assert [el["tag"] for el in elements] == ["markdown", "collapsible_panel", "column_set"]
    assert front.splitlines() == [
        "**18-28K · 杭州 · 优先投**",
        "**工作**：负责企业级 Agent 工作流编排与工具集成",
        "**留意**：岗位描述要求具备跨系统工作流编排与线上稳定性排查经验…",
    ]
    panel = elements[1]
    assert panel["expanded"] is False
    assert panel["header"]["title"] == {"tag": "markdown", "content": "<font color='grey'>展开查看完整留意</font>"}
    panel_content = panel["elements"][0]["content"]
    assert panel_content == f"**留意**：{long_risk.rstrip('。')}"
    assert "负责企业级 Agent 工作流编排与工具集成" not in panel_content
    assert not any(angle in str(card) for angle in item["overall"]["pitch_angles"])

    serialized = json.dumps(card, ensure_ascii=False)
    forbidden = (
        "面试提示", "突出多步骤", "工作流编排与 B 端", "五维", "dim_score", "86分",
        "第 2 轮", "仅记意向",
        "EV-02", "EV-06", "EV-99", "STRONG_APPLY", "APPLY", "REVIEW", "SKIP", "TECH_REVIEW",
        "MATCHED", "PARTIAL_TRANSFERABLE", "EVIDENCE_MISSING", "HARD_GAP",
        "MUST", "PREFERRED", "NOT_MENTIONED",
        "ai_workflow_architecture", "delivery_qa_iteration", "domain_business_transfer",
        "engineering_stack_fit", "role_constraints_fit",
        "evidence_badges", "matched_evidence_ids", "guardrail_audit",
    )
    assert all(token not in serialized for token in forbidden)


def test_card_job_summary_variants_and_empty_risk_omission():
    from app.feishu_worker import card_content

    for raw in (
        "负责 Agent 工作流编排。",
        "- 负责 Agent 工作流编排\n- 对接客户验收",
        [None, "", "1. 负责 Agent 工作流编排", "2、对接客户验收"],
    ):
        card = card_content(_base_card_item(job_summary=raw))
        assert card["body"]["elements"][0]["content"].splitlines()[1] == "**工作**：负责 Agent 工作流编排"
        assert "对接客户验收" not in str(card)

    legacy = card_content(_base_card_item(
        jd_text="公司名称：示例科技\n职位名称：工程师\n负责 AI 工作流开发与客户验收，要求熟悉 Python。" + "详情" * 80,
    ))
    work = legacy["body"]["elements"][0]["content"].splitlines()[1]
    assert "公司名称" not in work and "负责 AI 工作流开发" in work
    assert len(work.removeprefix("**工作**：")) <= 34

    for empty_risk in (None, "", "   ", "无", "暂无", "无风险", "无明显风险", "无明显缺口", "注意：暂无明显缺口。"):
        card = card_content(_base_card_item(job_summary="搭建企业智能体工作流", card_risk_line=empty_risk))
        assert card["body"]["elements"][0]["content"].splitlines() == [
            "**18-28K · 杭州 · 优先投**",
            "**工作**：搭建企业智能体工作流",
        ]

    for prefixed, expected in [
        ("主要风险：需3年以上经验", "**留意**：需3年以上经验"),
        ("最大缺口是缺少行业经验", "**留意**：缺少行业经验"),
        ("留意：需接受出差", "**留意**：需接受出差"),
        ("注意：要求计算机专业", "**留意**：要求计算机专业"),
        ("提醒：大小周作息待确认", "**留意**：大小周作息待确认"),
    ]:
        card = card_content(_base_card_item(job_summary="搭建企业工作流", card_risk_line=prefixed))
        assert card["body"]["elements"][0]["content"].splitlines()[2] == expected

    minimal = card_content(_base_card_item(card_risk_line=None, pitch_angles=["只用于面试"]))
    assert minimal["body"]["elements"][0]["content"] == "**18-28K · 杭州 · 优先投**"
    assert "只用于面试" not in str(minimal)


@pytest.mark.parametrize("raw_company,expected_company", [
    ("杭州星辰（20-99人）", "杭州星辰"),
    ("湖州云梯科技有限公司（100-499人，B轮）", "湖州云梯科技有限公司"),
    ("杭州火呗文化传媒（100-499人，页面简称）", "杭州火呗文化传媒"),
    ("杭州巨盈化妆品（MISTINE，500-999人）", "杭州巨盈化妆品（MISTINE）"),
    ("滴滴（5000–10000人）", "滴滴"),
    ("某公司（猎头）", "某公司（猎头）"),
    ("杭州某某人工智能科技有限公司（100-499人，D轮及以上）", "杭州某某人工智能科技有限公司"),
    ("星火科技（1000人以上，不需要融资，Pre-A轮，IPO）", "星火科技"),
])
def test_card_strips_company_parenthetical_noise_before_truncation(raw_company, expected_company):
    from app.feishu_worker import card_content

    card = card_content(_base_card_item(company=raw_company))
    assert card["header"]["title"]["content"] == f"{expected_company} · Agent 应用工程师"


def test_mobile_card_truncates_long_duty_risk_and_handles_tech_error_reason():
    from app.feishu_worker import card_content

    card = card_content(_base_card_item(
        company="滴滴（5000–10000人）",
        job_summary=["3年经验以上" + "很长" * 40],
        card_risk_line="最大缺口是" + "缺少行业经验" * 9,
    ))
    assert card["header"]["title"]["content"] == "滴滴 · Agent 应用工程师"
    _, work, note = card["body"]["elements"][0]["content"].splitlines()
    assert work.startswith("**工作**：3年经验以上") and work.endswith("…")
    assert note.startswith("**留意**：缺少行业经验") and note.endswith("…")
    assert len(work.removeprefix("**工作**：")) <= 34 and len(note.removeprefix("**留意**：")) <= 28

    tech = card_content(_base_card_item(
        company="某公司（猎头）", eval_status="NEEDS_REVIEW_TECH_ERROR",
        tech_error_reason="上游限流", card_risk_line="不能误判为经验不足",
    ))
    assert "（猎头）" in tech["header"]["title"]["content"]
    assert tech["body"]["elements"][0]["content"] == "**18-28K · 杭州 · 评估异常**\n**原因**：上游限流"

    tech_default = card_content(_base_card_item(
        eval_status="NEEDS_REVIEW_TECH_ERROR", tech_error_reason="", card_risk_line="",
    ))
    assert tech_default["body"]["elements"][0]["content"] == (
        "**18-28K · 杭州 · 评估异常**\n**原因**：评估未完成，请核对岗位要求"
    )


@pytest.mark.parametrize("item,track,expected", [
    ({"track_a_decision": "APPLY", "track_a_score": None}, "a", "APPLY"),
    ({"track_b_decision": "STRONG_APPLY", "track_b_score": None}, "b", "STRONG_APPLY"),
    ({"track_a_decision": "TECH_REVIEW", "track_a_score": None}, "a", "TECH_REVIEW"),
    ({"track_a_decision": "STRONG_APPLY", "track_a_score": 82}, "a", "STRONG_APPLY(82)"),
    ({"track_b_decision": "SKIP", "track_b_score": 0}, "b", "SKIP(0)"),
])
def test_bitable_track_formats_v2_and_legacy_v1(item, track, expected):
    from app.feishu_worker import _track

    assert _track(item, track) == expected


@pytest.mark.parametrize("raw_url,expected_url", [
    ("https://example.com/jobs/123", "https://example.com/jobs/123"),
    ("  http://example.com/jobs/456?from=list  ", "http://example.com/jobs/456?from=list"),
    ("", None),
    (None, None),
    ("javascript:alert(1)", None),
    ("ftp://example.com/jobs/1", None),
    ("https://user:pass@example.com/jobs/1", None),
    ("https://example.com/jobs/1 bad", None),
    ("https://example.com/jobs/1\nbad", None),
])
def test_card_action_buttons_and_safe_open_url(raw_url, expected_url):
    from app.feishu_worker import card_content, settled_card_content

    item = _base_card_item(url=raw_url)
    card = card_content(item)
    elements = card["body"]["elements"]
    action_idx = next(idx for idx, el in enumerate(elements) if el["tag"] == "column_set")
    action_row = elements[action_idx]
    assert action_row["flex_mode"] == "none" and action_row["horizontal_spacing"] == "small"
    assert len(action_row["columns"]) == 2
    for col in action_row["columns"]:
        assert col["width"] == "weighted" and col["weight"] == 1
        assert col["elements"][0]["width"] == "fill"

    buttons = [col["elements"][0] for col in action_row["columns"]]
    assert buttons[0]["type"] == "primary_filled" and buttons[0]["text"]["content"] == "加入待投"
    assert buttons[0]["behaviors"] == [{
        "type": "callback",
        "value": {"approval_id": item["approval_id"], "decision_round": 2, "decision": "approved"},
    }]
    assert buttons[1]["type"] == "default" and buttons[1]["text"]["content"] == "暂不考虑"
    assert buttons[1]["behaviors"] == [{
        "type": "callback",
        "value": {"approval_id": item["approval_id"], "decision_round": 2, "decision": "rejected"},
    }]

    standalone_buttons = [el for el in elements if el["tag"] == "button"]
    settled = settled_card_content(item["job_id"], 2, item["summary"], "approved", url=raw_url)
    assert all(el["tag"] != "column_set" for el in settled["body"]["elements"])
    settled_buttons = [el for el in settled["body"]["elements"] if el["tag"] == "button"]

    if expected_url:
        expected_btn = {
            "tag": "button",
            "type": "primary_text",
            "width": "fill",
            "size": "small",
            "text": {"tag": "plain_text", "content": "查看原岗位"},
            "behaviors": [{
                "type": "open_url",
                "default_url": expected_url,
                "pc_url": "",
                "ios_url": "",
                "android_url": "",
            }],
        }
        assert [el["tag"] for el in elements] == ["markdown", "column_set", "button"]
        assert standalone_buttons == [expected_btn]
        assert settled_buttons == [expected_btn]
    else:
        assert [el["tag"] for el in elements] == ["markdown", "column_set"]
        assert standalone_buttons == []
        assert settled_buttons == []

    # Backwards-compatible 4-arg settled_card_content call still works
    legacy_settled = settled_card_content(item["job_id"], 2, item["summary"], "rejected")
    assert len(legacy_settled["body"]["elements"]) == 1


def test_callback_settled_card_preserves_standalone_open_url_button(api, store):
    feishu = Mock()
    create = feishu.im.v1.message.create
    create.return_value = CreateMessageResponse({"code": 0, "data": {"message_id": "om_card_url"}})
    worker = Worker(api, feishu, store.allowed)
    handler = worker.handler()

    message(handler, text="https://example.org/jobs/999\n" + TEXT, mid="om_with_url")
    assert worker.dispatch_one()
    card_json = json.loads(create.call_args.args[0].request_body.content)
    elements = card_json["body"]["elements"]
    assert [el["tag"] for el in elements] == ["markdown", "collapsible_panel", "column_set", "button"]
    action_row = elements[2]
    assert len(action_row["columns"]) == 2
    link = elements[3]
    assert link["width"] == "fill" and link["size"] == "small" and link["text"]["content"] == "查看原岗位"
    assert link["behaviors"][0]["default_url"] == "https://example.org/jobs/999"

    approve_val = action_row["columns"][0]["elements"][0]["behaviors"][0]["value"]
    resp = callback(handler, approve_val)
    settled = json.loads(lark.JSON.marshal(resp))["card"]["data"]
    assert all(el["tag"] not in ("column_set", "collapsible_panel") for el in settled["body"]["elements"])
    assert [el["tag"] for el in settled["body"]["elements"]] == ["markdown", "button"]
    settled_btn = settled["body"]["elements"][1]
    assert settled_btn["width"] == "fill" and settled_btn["size"] == "small"
    assert settled_btn["text"]["content"] == "查看原岗位"
    assert settled_btn["behaviors"][0]["default_url"] == "https://example.org/jobs/999"


def test_non_overflow_card_has_no_collapsible_panel():
    from app.feishu_worker import card_content

    duty_34 = "负责企业智能体工作流平台搭建上线并持续推进日常运行稳定性优化及迭代支持"[:34]
    note_28 = "需核实企业工作流并发与驻场要求及日常跨部门协同支持比例项"[:28]
    assert len(duty_34) == 34 and len(note_28) == 28

    card = card_content(_base_card_item(job_summary=duty_34, card_risk_line=note_28))
    elements = card["body"]["elements"]
    assert [el["tag"] for el in elements] == ["markdown", "column_set"]
    assert elements[0]["content"].splitlines() == [
        "**18-28K · 杭州 · 优先投**",
        f"**工作**：{duty_34}",
        f"**留意**：{note_28}",
    ]


def test_only_risk_overflow_breaks_on_ascii_comma_and_builds_exact_panel():
    from app.feishu_worker import card_content

    short_duty = "负责智能体工作流编排与工具集成"
    real_risk = "硬性要求2-5年数字化转型/AI HRIS经验,目前处于转型期暂缺对应履历"
    assert len(short_duty) <= 34 and len(real_risk) > 28

    card = card_content(_base_card_item(job_summary=short_duty, card_risk_line=real_risk))
    elements = card["body"]["elements"]
    assert [el["tag"] for el in elements] == ["markdown", "collapsible_panel", "column_set"]
    assert elements[0]["content"].splitlines() == [
        "**18-28K · 杭州 · 优先投**",
        f"**工作**：{short_duty}",
        "**留意**：硬性要求2-5年数字化转型/AI HRIS经验…",
    ]
    panel = elements[1]
    assert panel == {
        "tag": "collapsible_panel",
        "expanded": False,
        "padding": "6px 10px 6px 10px",
        "vertical_spacing": "8px",
        "border": {"color": "grey", "corner_radius": "6px"},
        "header": {
            "title": {
                "tag": "markdown",
                "content": "<font color='grey'>展开查看完整留意</font>",
            },
            "vertical_align": "center",
            "padding": "4px 8px 4px 8px",
            "icon": {
                "tag": "standard_icon",
                "token": "down-small-ccm_outlined",
                "color": "grey",
                "size": "16px 16px",
            },
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "elements": [{"tag": "markdown", "content": f"**留意**：{real_risk}"}],
    }
    assert short_duty not in panel["elements"][0]["content"]


def test_both_duty_and_risk_overflow_combines_panel():
    from app.feishu_worker import card_content

    long_duty = "负责搭建企业智能体工作流平台，对接多业务系统并推进上线验收与日常运行稳定性优化"
    long_risk = "要求具备三年以上数字化转型/AI HRIS经验，同时需要适应短期跨城市出差安排"
    card = card_content(_base_card_item(job_summary=long_duty, card_risk_line=long_risk))
    elements = card["body"]["elements"]
    assert [el["tag"] for el in elements] == ["markdown", "collapsible_panel", "column_set"]
    panel = elements[1]
    assert panel["header"]["title"] == {"tag": "markdown", "content": "<font color='grey'>展开查看完整内容</font>"}
    assert panel["elements"][0]["content"] == f"**工作**：{long_duty}\n**留意**：{long_risk}"


def test_only_duty_or_tech_reason_overflow_panel():
    from app.feishu_worker import card_content

    long_duty = "负责搭建企业智能体工作流平台，对接多业务系统并推进上线验收与日常运行稳定性优化"
    short_risk = "需核实日常驻场支持频率"
    duty_only = card_content(_base_card_item(job_summary=long_duty, card_risk_line=short_risk))
    assert [el["tag"] for el in duty_only["body"]["elements"]] == ["markdown", "collapsible_panel", "column_set"]
    duty_panel = duty_only["body"]["elements"][1]
    assert duty_panel["header"]["title"] == {"tag": "markdown", "content": "<font color='grey'>展开查看完整工作</font>"}
    assert duty_panel["elements"][0]["content"] == f"**工作**：{long_duty}"
    assert short_risk not in duty_panel["elements"][0]["content"]

    short_duty = "负责企业工作流搭建与对接"
    long_reason = "模型返回 JSON 不符合 eval.v2 格式，且 upstream 响应包含未预期字段导致校验失败"
    reason_only = card_content(_base_card_item(
        eval_status="NEEDS_REVIEW_TECH_ERROR",
        track_a_decision="TECH_REVIEW",
        track_b_decision="TECH_REVIEW",
        job_summary=short_duty,
        tech_error_reason=long_reason,
        card_risk_line="不应展示为留意",
    ))
    assert [el["tag"] for el in reason_only["body"]["elements"]] == ["markdown", "collapsible_panel", "column_set"]
    front_lines = reason_only["body"]["elements"][0]["content"].splitlines()
    assert front_lines[1] == f"**工作**：{short_duty}"
    assert front_lines[2].startswith("**原因**：") and front_lines[2].endswith("…")
    reason_panel = reason_only["body"]["elements"][1]
    assert reason_panel["header"]["title"] == {"tag": "markdown", "content": "<font color='grey'>展开查看完整原因</font>"}
    assert reason_panel["elements"][0]["content"] == f"**原因**：{long_reason}"
    assert short_duty not in reason_panel["elements"][0]["content"]


def test_action_area_and_settled_card_with_and_without_panel():
    from app.feishu_worker import card_content, settled_card_content

    url = "https://example.com/jobs/888"
    for duty, expected_tags in [
        ("负责企业级工作流搭建与上线", ["markdown", "column_set", "button"]),
        ("负责搭建企业智能体工作流平台，对接多业务系统并推进上线验收与稳定性保障", ["markdown", "collapsible_panel", "column_set", "button"]),
    ]:
        item = _base_card_item(job_summary=duty, card_risk_line="需核实驻场比例", url=url)
        elements = card_content(item)["body"]["elements"]
        assert [el["tag"] for el in elements] == expected_tags
        action_row = elements[-2]
        assert action_row["tag"] == "column_set" and len(action_row["columns"]) == 2
        for col in action_row["columns"]:
            assert col["width"] == "weighted" and col["weight"] == 1
        assert [col["elements"][0]["text"]["content"] for col in action_row["columns"]] == ["加入待投", "暂不考虑"]
        open_btn = elements[-1]
        assert open_btn["tag"] == "button" and open_btn["width"] == "fill" and open_btn["size"] == "small"
        assert open_btn["text"]["content"] == "查看原岗位"

        settled = settled_card_content(item["job_id"], 2, item["summary"], "approved", url=url)
        assert [el["tag"] for el in settled["body"]["elements"]] == ["markdown", "button"]
        assert all(el["tag"] != "collapsible_panel" for el in settled["body"]["elements"])


def test_decision_view_preserves_long_job_summary_and_risk_up_to_160_chars():
    import sqlite3
    from app.store import decision_view

    summary_130 = ("负责企业级多智能体工作流编排与工具调用平台搭建，对接业务团队完成需求拆解和上线验收并持续优化稳定性与响应性能表现" * 3)[:130]
    risk_130 = ("要求具备三年以上数字化转型与系统集成项目交付经验，需确认驻场支持频率、多系统联调边界以及跨团队研发分工范围和值班安排" * 3)[:130]
    assert len(summary_130) == 130 and len(risk_130) == 130

    result_json = json.dumps({
        "schema_version": "eval.v2",
        "eval_status": "SCORED",
        "track_a_decision": "APPLY",
        "track_b_decision": "STRONG_APPLY",
        "matched_evidence_ids": ["EV-02"],
        "evidence_levels": {"EV-02": "L4"},
        "overall": {
            "job_summary": summary_130,
            "fit_summary": "",
            "card_risk_line": risk_130,
            "pitch_angles": [],
        },
        "tech_error_reason": None,
    }, ensure_ascii=False)

    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT ? AS company, ? AS title, ? AS location, ? AS salary, ? AS url, ? AS jd_text, ? AS result",
            ("示例科技", "Agent 工程师", "杭州", "20-30K", "https://example.com/j/1", "负责工作流搭建", result_json),
        ).fetchone()

    view = decision_view(row)
    assert view["job_summary"] == summary_130
    assert view["card_risk_line"] == risk_130
    assert len(view["job_summary"]) == 130 and len(view["card_risk_line"]) == 130
