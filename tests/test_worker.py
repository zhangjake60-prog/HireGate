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
    assert "已处理（加入待投）" in settled["header"]["title"]["content"]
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
    assert card_json["header"]["title"]["content"] == "公司未注明 · AI 解决方案工程师（杭州·滨江）"
    div_text = card_json["body"]["elements"][0]["content"]
    lines = div_text.splitlines()
    assert lines[0] == "**杭州·滨江 · 技术复核（工程 待复核 / 产品 待复核）**"
    work_line = next(line for line in lines if line.startswith("**工作内容**："))
    work_summary = work_line.removeprefix("**工作内容**：")
    assert len(work_summary) <= 140
    assert "AI 解决方案工程师" in work_summary and "微信小程序开发" in work_summary
    assert "**适配结论**" not in div_text
    serialized = json.dumps(card_json, ensure_ascii=False)
    assert all(secret not in serialized for secret in ("王经理", "13987654321", "hr_wx9988", "hr@secret.com", "ou_leak999"))
    footer_text = card_json["body"]["elements"][-1]["content"]
    assert footer_text == "<font color='grey'>第 1 轮 · 仅记录意向，不会投递简历</font>"
    assert card_json["config"]["update_multi"] is True

    # Click rejected button and confirm in-place settled card
    action_row = next(el for el in card_json["body"]["elements"] if el["tag"] == "column_set")
    reject_val = action_row["columns"][1]["elements"][0]["behaviors"][0]["value"]
    resp = callback(handler, reject_val)
    marshaled = json.loads(lark.JSON.marshal(resp))
    assert marshaled["toast"] == {"type": "success", "content": "已记录「暂不考虑」"}
    updated = marshaled["card"]["data"]
    assert updated["schema"] == "2.0" and "elements" not in updated
    assert updated["header"]["title"]["content"] == "HireGate · 已处理（暂不考虑）"
    assert updated["header"]["template"] == "grey"
    assert len(updated["body"]["elements"]) == 1 and updated["body"]["elements"][0]["tag"] == "markdown"
    updated_text = updated["body"]["elements"][0]["content"]
    assert "AI 解决方案工程师" in updated_text and "暂不考虑" in updated_text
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
        "**18-28K · 杭州 · 强烈推荐（工程 88分 / 产品 71分）**",
        "green",
    ),
    (
        {"track_b_decision": "SKIP", "track_b_score": 40, "track_a_decision": "APPLY", "track_a_score": 68},
        "**18-28K · 杭州 · 建议投递（工程 40分 / 产品 68分）**",
        "blue",
    ),
    (
        {"track_b_decision": "REVIEW", "track_b_score": 58, "track_a_decision": "SKIP", "track_a_score": 41},
        "**18-28K · 杭州 · 待人工复核（工程 58分 / 产品 41分）**",
        "orange",
    ),
    (
        {"eval_status": "HARD_REJECTED", "track_b_decision": "SKIP", "track_b_score": None,
         "track_a_decision": "SKIP", "track_a_score": None},
        "**18-28K · 杭州 · 建议跳过（工程 未评分 / 产品 未评分）**",
        "grey",
    ),
    (
        {"eval_status": "NEEDS_REVIEW_TECH_ERROR", "track_b_decision": "TECH_REVIEW", "track_b_score": None,
         "track_a_decision": "TECH_REVIEW", "track_a_score": None, "tech_error_reason": "上游限流"},
        "**18-28K · 杭州 · 技术复核（工程 待复核 / 产品 待复核）**",
        "orange",
    ),
])
def test_card_decision_labels_templates_and_track_order(overrides, expected_line, expected_template):
    from app.feishu_worker import card_content

    card = card_content(_base_card_item(**overrides))
    assert card["schema"] == "2.0" and "elements" not in card
    assert card["header"]["template"] == expected_template
    assert card["header"]["title"]["content"] == "示例科技 · Agent 应用工程师"
    front = card["body"]["elements"][0]["content"]
    assert front.splitlines()[0] == expected_line
    assert all(el.get("tag") != "collapsible_panel" for el in card["body"]["elements"])


@pytest.mark.parametrize("salary,location,expected_bar", [
    ("18-28K", "杭州", "**18-28K · 杭州 · 强烈推荐（工程 86分 / 产品 74分）**"),
    ("18-28K", "", "**18-28K · 强烈推荐（工程 86分 / 产品 74分）**"),
    ("", "杭州", "**杭州 · 强烈推荐（工程 86分 / 产品 74分）**"),
    ("", "", "**强烈推荐（工程 86分 / 产品 74分）**"),
    (None, None, "**强烈推荐（工程 86分 / 产品 74分）**"),
])
def test_card_key_info_bar_omits_empty_salary_and_location(salary, location, expected_bar):
    from app.feishu_worker import card_content

    card = card_content(_base_card_item(salary=salary, location=location))
    first_line = card["body"]["elements"][0]["content"].splitlines()[0]
    assert first_line == expected_bar
    assert "薪资未披露" not in json.dumps(card, ensure_ascii=False)
    assert "· ·" not in first_line and not first_line.startswith("**·") and not first_line.endswith("·**")


def test_card_front_new_structure_and_slim_collapsible_panel():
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
    assert "**工作内容**\n• 负责企业级 Agent 工作流编排与工具集成" in front
    assert "• 对接客户推进需求拆解与验收上线" in front
    assert "• 维护 Python 接口与自动化回归测试" in front
    assert "第四条超出上限" not in front
    assert "**适配结论**：工作流编排与 B 端交付验收高度契合，工程栈具备良好迁移基础" in front
    risk_line = next(line for line in front.splitlines() if line.startswith("**核心风险**："))
    assert len(risk_line.removeprefix("**核心风险**：")) <= 100
    assert risk_line.endswith("…")
    assert "核心面试切入点" not in front
    assert "突出多步骤 Agent 工作流编排" not in front

    panel = elements[1]
    assert panel["tag"] == "collapsible_panel" and panel["expanded"] is False
    assert panel["header"]["title"]["content"] == "**展开查看 5 维评分与面试提示**"
    panel_els = panel["elements"]
    assert len(panel_els) == 3 and panel_els[1] == {"tag": "hr"}
    dim_lines = panel_els[0]["content"].splitlines()
    assert len(dim_lines) == 5
    assert dim_lines[0].startswith("• **AI 工作流架构** 92分（充分支持）：")
    assert dim_lines[0].endswith("；缺口：无")
    assert dim_lines[1] == "• **交付验收迭代** 85分（充分支持）：独立推进交付验收；缺口：无"
    assert dim_lines[2] == "• **业务迁移** 45分（待核实）：涉及行业知识库搭建；缺口：垂直行业术语需补充"
    assert dim_lines[3] == "• **工程栈** 70分（部分可迁移）：熟悉 Python 与 HTTP API；缺口：高并发调优经验较少"
    assert dim_lines[4].startswith("• **岗位硬条件** 15分（存在硬缺口）：要求驻场支持；缺口：")
    assert all(len(line) <= 115 for line in dim_lines)
    assert len(panel_els[0]["content"]) < 600

    pitches_lines = panel_els[2]["content"].splitlines()
    assert pitches_lines[0] == "**面试提示**"
    assert len(pitches_lines) == 4  # header + top 3 items only
    for idx, line in enumerate(pitches_lines[1:], 1):
        prefix = f"{idx}. "
        assert line.startswith(prefix)
        assert len(line.removeprefix(prefix)) <= 50
    assert "第四条提示" not in panel_els[2]["content"]

    serialized = json.dumps(card, ensure_ascii=False)
    forbidden = (
        "EV-02", "EV-06", "EV-99", "STRONG_APPLY", "APPLY", "REVIEW", "SKIP", "TECH_REVIEW",
        "MATCHED", "PARTIAL_TRANSFERABLE", "EVIDENCE_MISSING", "HARD_GAP",
        "MUST", "PREFERRED", "NOT_MENTIONED",
        "ai_workflow_architecture", "delivery_qa_iteration", "domain_business_transfer",
        "engineering_stack_fit", "role_constraints_fit",
        "evidence_badges", "matched_evidence_ids", "guardrail_audit",
    )
    assert all(token not in serialized for token in forbidden)


def test_card_job_summary_variants_and_legacy_omission():
    from app.feishu_worker import card_content

    # Single-line string job_summary
    single = card_content(_base_card_item(job_summary="负责企业 AI 工作流设计与客户上线交付验收。"))
    assert "**工作内容**：负责企业 AI 工作流设计与客户上线交付验收。" in single["body"]["elements"][0]["content"]

    # Multi-line string job_summary -> bullet list
    multi = card_content(_base_card_item(job_summary="- 负责 Agent 工作流搭建\n- 对接客户完成交付验收"))
    assert "**工作内容**\n• 负责 Agent 工作流搭建\n• 对接客户完成交付验收" in multi["body"]["elements"][0]["content"]

    # Numbered list items strip numbering prefixes cleanly without corrupting numeric content like "3年经验"
    numbered = card_content(_base_card_item(
        job_summary=["1. 负责 Agent 工作流编排", "2、对接客户验收", "3) 3年经验以上"],
    ))
    assert (
        "**工作内容**\n• 负责 Agent 工作流编排\n• 对接客户验收\n• 3年经验以上"
        in numbered["body"]["elements"][0]["content"]
    )

    # Legacy item without job_summary/fit_summary, with fallback jd_text
    legacy = card_content(_base_card_item(
        jd_text="公司名称：示例科技\n职位名称：工程师\n负责 AI 工作流开发与客户验收，要求熟悉 Python。" + "详情" * 80,
    ))
    legacy_front = legacy["body"]["elements"][0]["content"]
    work_line = next(line for line in legacy_front.splitlines() if line.startswith("**工作内容**："))
    assert "公司名称" not in work_line and "负责 AI 工作流开发" in work_line
    assert len(work_line.removeprefix("**工作内容**：")) <= 140
    assert "**适配结论**" not in legacy_front

    # Completely missing job_summary, fit_summary, and jd_text -> omitted cleanly
    minimal = card_content(_base_card_item())
    minimal_front = minimal["body"]["elements"][0]["content"]
    assert "**工作内容**" not in minimal_front and "**适配结论**" not in minimal_front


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
        assert standalone_buttons == [expected_btn]
        assert elements[action_idx + 1] == expected_btn
        assert settled_buttons == [expected_btn]
    else:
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
    action_idx = next(idx for idx, el in enumerate(elements) if el["tag"] == "column_set")
    assert len(elements[action_idx]["columns"]) == 2
    assert elements[action_idx + 1]["tag"] == "button"
    assert elements[action_idx + 1]["behaviors"][0]["default_url"] == "https://example.org/jobs/999"

    approve_val = elements[action_idx]["columns"][0]["elements"][0]["behaviors"][0]["value"]
    resp = callback(handler, approve_val)
    settled = json.loads(lark.JSON.marshal(resp))["card"]["data"]
    assert all(el["tag"] != "column_set" for el in settled["body"]["elements"])
    assert [el["tag"] for el in settled["body"]["elements"]] == ["markdown", "button"]
    settled_btn = settled["body"]["elements"][1]
    assert settled_btn["width"] == "fill" and settled_btn["size"] == "small"
    assert settled_btn["text"]["content"] == "查看原岗位"
    assert settled_btn["behaviors"][0]["default_url"] == "https://example.org/jobs/999"
