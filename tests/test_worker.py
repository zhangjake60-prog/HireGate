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
    div_text = card_json["body"]["elements"][0]["content"]
    first_line = div_text.splitlines()[0]
    assert first_line.startswith("岗位摘要：")
    summary = first_line.removeprefix("岗位摘要：")
    assert len(summary) <= 120
    assert "AI 解决方案工程师" in summary and "微信小程序开发" in summary
    assert all(secret not in div_text for secret in ("王经理", "13987654321", "hr_wx9988", "hr@secret.com", "ou_leak999"))
    footer_text = card_json["body"]["elements"][-1]["content"]
    assert "第 1 轮" in footer_text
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
        "**强烈推荐 · 工程轨 88 分 / 产品轨 71 分**",
        "green",
    ),
    (
        {"track_b_decision": "SKIP", "track_b_score": 40, "track_a_decision": "APPLY", "track_a_score": 68},
        "**建议投递 · 工程轨 40 分 / 产品轨 68 分**",
        "blue",
    ),
    (
        {"track_b_decision": "REVIEW", "track_b_score": 58, "track_a_decision": "SKIP", "track_a_score": 41},
        "**待人工复核 · 工程轨 58 分 / 产品轨 41 分**",
        "orange",
    ),
    (
        {"eval_status": "HARD_REJECTED", "track_b_decision": "SKIP", "track_b_score": None,
         "track_a_decision": "SKIP", "track_a_score": None},
        "**建议跳过 · 工程轨 未评分 / 产品轨 未评分**",
        "grey",
    ),
    (
        {"eval_status": "NEEDS_REVIEW_TECH_ERROR", "track_b_decision": "TECH_REVIEW", "track_b_score": None,
         "track_a_decision": "TECH_REVIEW", "track_a_score": None, "tech_error_reason": "上游限流"},
        "**技术复核 · 工程轨 待复核 / 产品轨 待复核**",
        "orange",
    ),
])
def test_card_decision_labels_templates_and_track_order(overrides, expected_line, expected_template):
    from app.feishu_worker import card_content

    card = card_content(_base_card_item(**overrides))
    assert card["schema"] == "2.0" and "elements" not in card
    assert card["header"]["template"] == expected_template
    assert card["header"]["title"]["content"] == "示例科技 · Agent 应用工程师 · 18-28K"
    front = card["body"]["elements"][0]["content"]
    assert expected_line in front
    assert all(el.get("tag") != "collapsible_panel" for el in card["body"]["elements"])


def test_card_front_full_risk_line_and_top_two_pitches_with_panel():
    from app.feishu_worker import card_content

    long_risk = (
        "岗位描述要求具备跨系统工作流编排与线上稳定性排查经验，"
        "同时需要独立对接业务团队完成从需求拆解到验收上线的完整交付周期，"
        "且需在面试中进一步核实驻场支持频率与多系统联调权责边界。"
    )
    assert len(long_risk) > 80
    item = _base_card_item(
        card_risk_line="",
        overall={
            "card_risk_line": long_risk,
            "pitch_angles": [
                "突出多步骤 Agent 工作流编排与异常重试落地经验",
                "展示 B 端客户需求拆解与上线验收闭环案例",
                "补充 Python API 集成与接口联调自动化测试实战",
            ],
        },
        dimensions=[
            {"dim_key": "role_constraints_fit", "jd_priority": "MUST", "evidence_status": "HARD_GAP",
             "dim_score": 15, "evidence_ids": ["EV-99"], "matched_max_level": "L0",
             "short_reason": "要求驻场支持", "gap_or_risk": "驻场周期较长需核实"},
            {"dim_key": "ai_workflow_architecture", "jd_priority": "MUST", "evidence_status": "MATCHED",
             "dim_score": 92, "evidence_ids": ["EV-02"], "matched_max_level": "L4",
             "short_reason": "负责 Agent 工作流编排", "gap_or_risk": ""},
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
    assert f"**核心风险**：{long_risk}" in front and "…" not in front
    assert "**核心面试切入点**" in front
    assert "• 突出多步骤 Agent 工作流编排与异常重试落地经验" in front
    assert "• 展示 B 端客户需求拆解与上线验收闭环案例" in front
    assert "补充 Python API 集成" not in front

    panel = elements[1]
    assert panel["tag"] == "collapsible_panel" and panel["expanded"] is False
    assert panel["header"]["title"]["content"] == "**展开查看 5 维度明细与全部切入点**"
    panel_els = panel["elements"]
    assert {"tag": "hr"} in panel_els
    dim_texts = [el["content"] for el in panel_els[:5]]
    assert [t.splitlines()[0] for t in dim_texts] == [
        "**AI 工作流架构** · 92 分 · 充分支持",
        "**交付验收迭代** · 85 分 · 充分支持",
        "**业务迁移** · 45 分 · 待核实",
        "**工程栈** · 70 分 · 部分可迁移",
        "**岗位硬条件** · 15 分 · 存在硬缺口",
    ]
    assert "简评：负责 Agent 工作流编排\n缺口：无明显缺口" in dim_texts[0]
    assert "简评：要求驻场支持\n缺口：驻场周期较长需核实" in dim_texts[4]

    pitches_md = panel_els[-1]["content"]
    assert "1. 突出多步骤 Agent 工作流编排与异常重试落地经验" in pitches_md
    assert "2. 展示 B 端客户需求拆解与上线验收闭环案例" in pitches_md
    assert "3. 补充 Python API 集成与接口联调自动化测试实战" in pitches_md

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
    from app.feishu_worker import card_content

    item = _base_card_item(url=raw_url)
    card = card_content(item)
    action_row = next(el for el in card["body"]["elements"] if el["tag"] == "column_set")
    assert action_row["flex_mode"] == "none" and action_row["horizontal_spacing"] == "small"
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
    if expected_url:
        assert len(buttons) == 3
        assert buttons[2]["type"] == "primary_text" and buttons[2]["text"]["content"] == "查看原岗位"
        assert buttons[2]["behaviors"] == [{
            "type": "open_url",
            "default_url": expected_url,
            "pc_url": "",
            "ios_url": "",
            "android_url": "",
        }]
    else:
        assert len(buttons) == 2
