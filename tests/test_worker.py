import json
import os
from time import monotonic
from unittest.mock import Mock

import certifi
import lark_oapi as lark
from lark_oapi.api.im.v1 import CreateMessageResponse

from app.feishu_worker import Worker, configure_direct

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
    assert all(x not in body.content for x in ("张三", "13000000000", "ou_owner", "杭州", "Python"))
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
    assert normal < 3 and json.loads(lark.JSON.marshal(reply))["toast"]["type"] == "success"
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
