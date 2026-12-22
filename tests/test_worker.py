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
    buttons = json.loads(body.content)["elements"][1]["actions"]
    assert [b["text"]["content"] for b in buttons] == ["加入待投", "暂不考虑"]
    value = buttons[0]["value"]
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
    assert "已处理（加入待投）" in marshaled["card"]["data"]["header"]["title"]["content"]
    assert all(el.get("tag") != "action" for el in marshaled["card"]["data"]["elements"])
    assert callback(handler, buttons[1]["value"]).toast.type == "warning"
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
    div_text = card_json["elements"][0]["text"]["content"]
    first_line = div_text.splitlines()[0]
    assert first_line.startswith("岗位摘要：")
    summary = first_line.removeprefix("岗位摘要：")
    assert len(summary) <= 120
    assert "AI 解决方案工程师" in summary and "微信小程序开发" in summary
    assert all(secret not in div_text for secret in ("王经理", "13987654321", "hr_wx9988", "hr@secret.com", "ou_leak999"))
    assert "第 1 轮" in div_text
    assert card_json["config"]["update_multi"] is True

    # Click rejected button and confirm in-place settled card
    reject_val = card_json["elements"][1]["actions"][1]["value"]
    resp = callback(handler, reject_val)
    marshaled = json.loads(lark.JSON.marshal(resp))
    assert marshaled["toast"] == {"type": "success", "content": "已记录「暂不考虑」"}
    updated = marshaled["card"]["data"]
    assert updated["header"]["title"]["content"] == "HireGate · 已处理（暂不考虑）"
    assert updated["header"]["template"] == "grey"
    assert len(updated["elements"]) == 1 and updated["elements"][0]["tag"] == "div"
    updated_text = updated["elements"][0]["text"]["content"]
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
    approve_val = card_json["elements"][1]["actions"][0]["value"]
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
    assert callback(handler, card_json["elements"][1]["actions"][0]["value"]).toast.type == "success"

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
