"""Feishu WSS adapter. No SQLite access, profile content or scoring here."""

import json
import logging
import os
import re
import threading

import certifi
import httpx

from .config import API_URL, allowed_ids, local_token

CHOICES = {"approved": "加入待投", "rejected": "暂不考虑"}
LOCAL_TIMEOUT = httpx.Timeout(1.2, connect=0.2, write=0.2, pool=0.2)


def configure_direct() -> None:
    for name in list(os.environ):
        if name.lower() in {"http_proxy", "https_proxy", "all_proxy", "ws_proxy", "wss_proxy"}:
            del os.environ[name]
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"
    os.environ["SSL_CERT_FILE"] = os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()


def card_content(item: dict) -> dict:
    buttons = [
        {"tag": "button", "type": "primary" if decision == "approved" else "default",
         "text": {"tag": "plain_text", "content": label},
         "value": {"approval_id": item["approval_id"], "decision_round": item["decision_round"],
                   "decision": decision}}
        for decision, label in CHOICES.items()
    ]
    return {
        "config": {"enable_forward": False},
        "header": {"title": {"tag": "plain_text", "content": "HireGate · 岗位待审"}},
        "elements": [
            {"tag": "div", "text": {"tag": "plain_text",
             "content": f"岗位 {item['job_id'][:8]} · 第 {item['decision_round']} 轮\n仅记录意向，不会投递简历。"}},
            {"tag": "action", "actions": buttons},
        ],
    }


def send_card(client, item):
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    body = (CreateMessageRequestBody.builder().receive_id(item["recipient"]).msg_type("interactive")
            .content(json.dumps(card_content(item), ensure_ascii=False)).uuid(item["uuid"]).build())
    request = CreateMessageRequest.builder().receive_id_type("open_id").request_body(body).build()
    response = client.im.v1.message.create(request)
    if not response.success():
        print(f"飞书拒绝发卡，错误码 {response.code}", flush=True)
        return "FAILED", None
    remote_id = response.data.message_id if response.data else None
    return ("SENT" if remote_id else "UNKNOWN"), remote_id


def toast(kind, text):
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

    return P2CardActionTriggerResponse({"toast": {"type": kind, "content": text}})


class Worker:
    def __init__(self, api: httpx.Client, feishu, allowed):
        self.api = api
        self.feishu = feishu
        self.allowed = allowed
        self.wake = threading.Event()

    def handler(self):
        import lark_oapi as lark

        return (lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(self.on_message)
                .register_p2_card_action_trigger(self.on_card_action).build())

    def on_message(self, data):
        event = data.event
        if not event or not event.message or not event.sender:
            return
        msg, sender = event.message, event.sender
        if msg.chat_type != "p2p" or msg.message_type != "text" or sender.sender_type != "user":
            return
        user = sender.sender_id.open_id if sender.sender_id else None
        tenant = sender.tenant_key or (data.header and data.header.tenant_key)
        if not msg.message_id or not tenant or user not in self.allowed:
            return
        try:
            payload = json.loads(msg.content or "{}")
        except ValueError:
            return
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str) or not text.strip():
            return
        result = self.api.post("/api/v1/jobs/submit", json={
            "channel": "feishu", "tenant": tenant, "message_id": msg.message_id,
            "sender_open_id": user, "text": text,
        }, timeout=LOCAL_TIMEOUT)
        if result.status_code in (403, 422):
            print("未收录，检查白名单和正文格式。", flush=True)
            return
        result.raise_for_status()
        job = result.json()
        print(f"岗位 {job['job_id'][:8]} · {job['status']}", flush=True)
        self.wake.set()

    def on_card_action(self, data):
        event = data.event
        user = event.operator.open_id if event and event.operator else None
        if not user or user not in self.allowed:
            return toast("error", "无审批权限")
        value = event.action.value if event.action else None
        if not isinstance(value, dict):
            return toast("error", "卡片参数无效")
        approval_id, number, decision = (value.get(k) for k in ("approval_id", "decision_round", "decision"))
        if (not isinstance(approval_id, str) or not re.fullmatch("[0-9a-f]{32}", approval_id)
                or type(number) is not int or not isinstance(decision, str) or decision not in CHOICES):
            return toast("error", "卡片参数无效")
        try:
            response = self.api.post(f"/api/v1/approvals/{approval_id}/decide", json={
                "open_id": user, "decision_round": number, "decision": decision,
            }, timeout=LOCAL_TIMEOUT)
            if response.status_code == 409:
                return toast("warning", "卡片已失效或已处理")
            if response.status_code == 403:
                return toast("error", "无审批权限")
            response.raise_for_status()
        except httpx.HTTPError:
            return toast("error", "未取得确认，请核对本机状态后重试")
        print(f"已记录 · {CHOICES[decision]}", flush=True)
        return toast("success", "已记录「" + CHOICES[decision] + "」")

    def dispatch_one(self) -> bool:
        item = self.api.post("/internal/cards/claim").raise_for_status().json()
        if not item:
            return False
        try:
            status, remote_id = send_card(self.feishu, item)
        except Exception as exc:
            # Transport/SDK exceptions do not prove that delivery failed.
            print(f"发卡结果待核对 · {type(exc).__name__}", flush=True)
            status, remote_id = "UNKNOWN", None
        self.api.post(f"/internal/cards/{item['uuid']}/receipt", json={
            "status": status, "remote_id": remote_id,
        }).raise_for_status()
        print(f"发卡 · {status}", flush=True)
        return True

    def dispatch_loop(self):
        while True:
            try:
                if self.dispatch_one():
                    continue
            except httpx.HTTPError:
                print("未能连接本机服务或确认发卡结果，请检查 FastAPI。", flush=True)
            self.wake.wait(10)
            self.wake.clear()


def hide_ws_url(record):
    # The SDK info message normally includes the full signed WebSocket URL.
    if "wss://" in record.getMessage():
        record.msg = "飞书长连接已建立" if "connected to " in record.getMessage() else "飞书长连接状态变化"
        record.args = ()
    return True


def main():
    allowed = allowed_ids()
    configure_direct()
    app_id, secret = (os.getenv(k, "").strip() for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"))
    if not app_id or not secret or not allowed:
        raise SystemExit("请在 .env 填写应用 ID、密钥和 FEISHU_ALLOWED_OPEN_IDS。空白名单全拒。")
    try:
        api = httpx.Client(base_url=API_URL, trust_env=False, timeout=2,
                           headers={"Authorization": f"Bearer {local_token()}"})
        api.get("/health").raise_for_status()
    except (FileNotFoundError, httpx.HTTPError):
        raise SystemExit("请先启动本机 HireGate FastAPI。") from None

    import lark_oapi as lark

    logging.getLogger("Lark").addFilter(hide_ws_url)
    client = (lark.Client.builder().app_id(app_id).app_secret(secret).timeout(5)
              .log_level(lark.LogLevel.WARNING).build())
    worker = Worker(api, client, allowed)
    threading.Thread(target=worker.dispatch_loop, daemon=True).start()
    print("正在直连飞书…", flush=True)
    try:
        lark.ws.Client(app_id, secret, event_handler=worker.handler(), log_level=lark.LogLevel.INFO).start()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
