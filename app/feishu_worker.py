"""Feishu WSS adapter. No SQLite access, profile content or scoring here."""

from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import threading
from uuid import NAMESPACE_URL, uuid5
from weakref import WeakKeyDictionary

import certifi
import httpx

from .config import API_URL, allowed_ids, bitable_target, local_token
from .jobs import (
    fallback_job_summary,
    safe_http_url as _safe_http_url,
    sanitize_summary,
    trim_summary_lines,
)

CHOICES = {"approved": "加入待投", "rejected": "暂不考虑"}
DECISION_LABELS = {
    "STRONG_APPLY": "强烈推荐",
    "APPLY": "建议投递",
    "REVIEW": "待人工复核",
    "SKIP": "建议跳过",
    "TECH_REVIEW": "技术复核",
}
DECISION_PRIORITY = {
    "STRONG_APPLY": 4,
    "APPLY": 3,
    "REVIEW": 2,
    "TECH_REVIEW": 1,
    "SKIP": 0,
}
DECISION_TEMPLATES = {
    "STRONG_APPLY": "green",
    "APPLY": "blue",
    "REVIEW": "orange",
    "TECH_REVIEW": "orange",
    "SKIP": "grey",
}
DIM_LABELS = {
    "ai_workflow_architecture": "AI 工作流架构",
    "delivery_qa_iteration": "交付验收迭代",
    "domain_business_transfer": "业务迁移",
    "engineering_stack_fit": "工程栈",
    "role_constraints_fit": "岗位硬条件",
}
DIM_ORDER = {key: index for index, key in enumerate(DIM_LABELS)}
EVIDENCE_STATUS_LABELS = {
    "MATCHED": "充分支持",
    "PARTIAL_TRANSFERABLE": "部分可迁移",
    "EVIDENCE_MISSING": "待核实",
    "HARD_GAP": "存在硬缺口",
}
LOCAL_TIMEOUT = httpx.Timeout(1.2, connect=0.2, write=0.2, pool=0.2)
NON_TEXT_REPLY = "暂仅支持纯文本岗位描述，请复制 JD 文字发送。"
PENDING_CONTENT_REPLY = "已记录为待补正文（未触发评估扣费），请补充完整 JD 文字。"
BITABLE_REQUIRED_FIELDS = ("岗位ID", "岗位摘要", "审批结论", "审批轮次", "决策时间",
                           "赛道A结论", "赛道B结论", "命中证据", "投递进度", "HR与面试反馈")
BITABLE_TEXT_TYPE = 1
# Each SDK client has one dispatch loop. Forget its checked tables when the client goes away.
_VERIFIED_TABLES = WeakKeyDictionary()
CN_TZ = timezone(timedelta(hours=8))


def configure_direct() -> None:
    for name in list(os.environ):
        if name.lower() in {"http_proxy", "https_proxy", "all_proxy", "ws_proxy", "wss_proxy"}:
            del os.environ[name]
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"
    os.environ["SSL_CERT_FILE"] = os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()


def _card_summary(item_summary: str | None, job_id: str) -> str:
    return sanitize_summary(item_summary or "", 120) or f"岗位 {job_id[:8]}"


def _track(item, track):
    decision = item.get(f"track_{track}_decision") or "REVIEW"
    score = item.get(f"track_{track}_score")
    return f"{decision}({score if score is not None else '待复核'})"


def _overall_decision(item: dict) -> str:
    if item.get("eval_status") == "NEEDS_REVIEW_TECH_ERROR":
        return "TECH_REVIEW"
    candidates = [
        decision
        for decision in (item.get("track_b_decision"), item.get("track_a_decision"))
        if isinstance(decision, str) and decision in DECISION_PRIORITY
    ]
    if not candidates:
        return "REVIEW"
    return max(candidates, key=DECISION_PRIORITY.__getitem__)


BULLET_PREFIX = re.compile(r"^(?:[•·\-*]+|\d+[.、)])\s*")


def _score_text(item: dict, track: str) -> str:
    score = item.get(f"track_{track}_score")
    if type(score) is int:
        return f"{score}分"
    if item.get("eval_status") == "HARD_REJECTED" and item.get(f"track_{track}_decision") == "SKIP":
        return "未评分"
    return "待复核"


def _clean_job_summary(item: dict, overall: dict) -> list[str] | str:
    raw = item.get("job_summary") or overall.get("job_summary")
    if isinstance(raw, list):
        cleaned_items = [
            text
            for entry in raw
            if isinstance(entry, str)
            and (text := BULLET_PREFIX.sub("", sanitize_summary(entry, 120)).strip())
        ]
        if trimmed := trim_summary_lines(cleaned_items, max_items=3, max_total=120):
            return trimmed
    elif isinstance(raw, str) and raw.strip():
        raw_lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if len(raw_lines) >= 2:
            cleaned_lines = [
                text
                for line in raw_lines
                if (text := BULLET_PREFIX.sub("", sanitize_summary(line, 120)).strip())
            ]
            trimmed = trim_summary_lines(cleaned_lines, max_items=3, max_total=120)
            if len(trimmed) >= 2:
                return trimmed
            if trimmed:
                return trimmed[0]
        elif text := sanitize_summary(raw_lines[0], 140):
            return text

    return fallback_job_summary(item.get("jd_text", ""), 140)


def _clean_pitch_angles(item: dict, overall: dict) -> list[str]:
    raw_angles = item.get("pitch_angles") or overall.get("pitch_angles")
    if not isinstance(raw_angles, list):
        return []
    cleaned = [
        text
        for angle in raw_angles
        if isinstance(angle, str) and (text := sanitize_summary(angle, 50))
    ]
    return cleaned[:3]


def _clean_dimensions(item: dict) -> list[dict]:
    raw_dims = item.get("dimensions")
    if not isinstance(raw_dims, list):
        return []
    filtered = [
        dim for dim in raw_dims
        if isinstance(dim, dict) and dim.get("dim_key") in DIM_LABELS
    ]
    return sorted(filtered, key=lambda dim: DIM_ORDER[dim["dim_key"]])


def _build_collapsible_panel(dimensions: list[dict], pitch_angles: list[str]) -> dict:
    panel_elements: list[dict] = []
    if dimensions:
        dim_lines: list[str] = []
        for dim in dimensions:
            dim_name = DIM_LABELS[dim["dim_key"]]
            score = dim.get("dim_score")
            score_text = f"{score}分" if type(score) is int else "待复核"
            status_label = EVIDENCE_STATUS_LABELS.get(dim.get("evidence_status"))
            status_part = f"（{status_label}）" if status_label else ""
            raw_reason = dim.get("short_reason")
            raw_gap = dim.get("gap_or_risk")
            reason = sanitize_summary(raw_reason if isinstance(raw_reason, str) else "", 40) or "暂无"
            gap = sanitize_summary(raw_gap if isinstance(raw_gap, str) else "", 40) or "无"
            dim_lines.append(f"• **{dim_name}** {score_text}{status_part}：{reason}；缺口：{gap}")
        panel_elements.append({"tag": "markdown", "content": "\n".join(dim_lines)})
    if dimensions and pitch_angles:
        panel_elements.append({"tag": "hr"})
    if pitch_angles:
        numbered = "\n".join(f"{idx}. {angle}" for idx, angle in enumerate(pitch_angles, 1))
        panel_elements.append({
            "tag": "markdown",
            "content": f"**面试提示**\n{numbered}",
        })
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "padding": "8px 12px 8px 12px",
        "vertical_spacing": "8px",
        "border": {"color": "grey", "corner_radius": "6px"},
        "header": {
            "title": {
                "tag": "markdown",
                "content": "**展开查看 5 维评分与面试提示**",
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
        "elements": panel_elements,
    }


def _button_column(button: dict) -> dict:
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "elements": [button],
    }


def _build_action_columns(item: dict) -> dict:
    buttons = [
        {
            "tag": "button",
            "type": "primary_filled" if decision == "approved" else "default",
            "width": "fill",
            "text": {"tag": "plain_text", "content": label},
            "behaviors": [
                {
                    "type": "callback",
                    "value": {
                        "approval_id": item["approval_id"],
                        "decision_round": item["decision_round"],
                        "decision": decision,
                    },
                }
            ],
        }
        for decision, label in CHOICES.items()
    ]
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "small",
        "columns": [_button_column(btn) for btn in buttons],
    }


def _build_open_url_button(url: str | None) -> dict | None:
    safe_url = _safe_http_url(url)
    if not safe_url:
        return None
    return {
        "tag": "button",
        "type": "primary_text",
        "width": "fill",
        "size": "small",
        "text": {"tag": "plain_text", "content": "查看原岗位"},
        "behaviors": [
            {
                "type": "open_url",
                "default_url": safe_url,
                "pc_url": "",
                "ios_url": "",
                "android_url": "",
            }
        ],
    }


def card_content(item: dict) -> dict:
    summary = _card_summary(item.get("summary"), item["job_id"])
    raw_company = item.get("company")
    raw_title = item.get("title")
    raw_salary = item.get("salary")
    raw_location = item.get("location")
    company = sanitize_summary(raw_company if isinstance(raw_company, str) else "", 24) or "公司未注明"
    role = (
        sanitize_summary(raw_title if isinstance(raw_title, str) else "", 36)
        or sanitize_summary(summary.split("｜")[0], 24)
    )
    salary = sanitize_summary(raw_salary if isinstance(raw_salary, str) else "", 24)
    location = sanitize_summary(raw_location if isinstance(raw_location, str) else "", 24)

    overall = item.get("overall") if isinstance(item.get("overall"), dict) else {}
    overall_decision = _overall_decision(item)
    overall_label = DECISION_LABELS.get(overall_decision, "待人工复核")
    eng_score_text = _score_text(item, "b")
    prod_score_text = _score_text(item, "a")

    verdict = f"{overall_label}（工程 {eng_score_text} / 产品 {prod_score_text}）"
    key_info = " · ".join(part for part in (salary, location, verdict) if part)
    front_lines = [f"**{key_info}**"]

    if item.get("eval_status") == "NEEDS_REVIEW_TECH_ERROR":
        raw_reason = item.get("tech_error_reason")
        reason = (
            sanitize_summary(raw_reason if isinstance(raw_reason, str) else "", 160)
            or "模型评估暂不可用，请人工核实"
        )
        front_lines.append(f"**技术复核原因**：{reason}")

    job_duties = _clean_job_summary(item, overall)
    if isinstance(job_duties, list):
        front_lines.append("**工作内容**")
        front_lines.extend(f"• {line}" for line in job_duties)
    elif job_duties:
        front_lines.append(f"**工作内容**：{job_duties}")

    raw_fit = item.get("fit_summary") or overall.get("fit_summary")
    fit = sanitize_summary(raw_fit if isinstance(raw_fit, str) else "", 80)
    if fit:
        front_lines.append(f"**适配结论**：{fit}")

    raw_risk = item.get("card_risk_line") or overall.get("card_risk_line")
    risk = sanitize_summary(raw_risk if isinstance(raw_risk, str) else "", 100) or "请核实岗位要求"
    front_lines.append(f"**核心风险**：{risk}")

    pitch_angles = _clean_pitch_angles(item, overall)
    dimensions = _clean_dimensions(item)
    body_elements: list[dict] = [{"tag": "markdown", "content": "\n".join(front_lines)}]
    if dimensions or pitch_angles:
        body_elements.append(_build_collapsible_panel(dimensions, pitch_angles))
    body_elements.append(_build_action_columns(item))
    if open_url_btn := _build_open_url_button(item.get("url")):
        body_elements.append(open_url_btn)
    body_elements.append({
        "tag": "markdown",
        "content": f"<font color='grey'>第 {item['decision_round']} 轮 · 仅记录意向，不会投递简历</font>",
    })

    return {
        "schema": "2.0",
        "config": {"enable_forward": False, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"{company} · {role}"},
            "template": DECISION_TEMPLATES.get(overall_decision, "orange"),
        },
        "body": {"elements": body_elements},
    }


def settled_card_content(
    job_id: str,
    decision_round: int,
    summary: str | None,
    decision: str,
    url: str | None = None,
) -> dict:
    label = CHOICES.get(decision, "已处理")
    clean = _card_summary(summary, job_id)
    elements: list[dict] = [
        {
            "tag": "markdown",
            "content": (
                f"岗位摘要：{clean}\n"
                f"岗位 {job_id[:8]} · 第 {decision_round} 轮\n"
                f"审批结论：{label}（已锁定，不可重复操作；仅记录意向，不会投递简历）"
            ),
        }
    ]
    if open_url_btn := _build_open_url_button(url):
        elements.append(open_url_btn)
    return {
        "schema": "2.0",
        "config": {"enable_forward": False, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"HireGate · 已处理（{label}）"},
            "template": "green" if decision == "approved" else "grey",
        },
        "body": {"elements": elements},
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


def reply_uuid(tenant: str, message_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"hiregate-reply:{tenant}:{message_id}"))


def reply_text(client, message_id: str, text: str, reply_key: str) -> bool:
    from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

    body = (ReplyMessageRequestBody.builder().msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False)).uuid(reply_key).build())
    request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
    try:
        response = client.im.v1.message.reply(request)
    except Exception as exc:
        print(f"单聊回复异常 · {type(exc).__name__}", flush=True)
        return False
    if not response.success():
        print(f"飞书拒绝回复，错误码 {response.code}", flush=True)
        return False
    return True


def ensure_bitable_fields(client, app_token: str, table_id: str) -> dict[str, int] | None:
    from lark_oapi.api.bitable.v1 import (
        AppTableField,
        CreateAppTableFieldRequest,
        ListAppTableFieldRequest,
    )

    existing: dict[str, int] = {}
    page_token = None
    while True:
        builder = (ListAppTableFieldRequest.builder()
                   .app_token(app_token).table_id(table_id).page_size(100))
        if page_token:
            builder = builder.page_token(page_token)
        response = client.bitable.v1.app_table_field.list(builder.build())
        if not response.success():
            print(f"查询多维表格字段失败，错误码 {response.code}", flush=True)
            return None
        data = response.data
        for field in (data.items or []) if data else []:
            if field.field_name:
                existing[field.field_name] = field.type if field.type is not None else BITABLE_TEXT_TYPE
        if not data or not data.has_more or not data.page_token:
            break
        page_token = data.page_token

    for name in BITABLE_REQUIRED_FIELDS:
        if name in existing:
            continue
        field_body = AppTableField.builder().field_name(name).type(BITABLE_TEXT_TYPE).build()
        req = (CreateAppTableFieldRequest.builder()
               .app_token(app_token).table_id(table_id).request_body(field_body).build())
        create_resp = client.bitable.v1.app_table_field.create(req)
        if not create_resp.success():
            print(f"补齐多维表格字段「{name}」失败，错误码 {create_resp.code}", flush=True)
            return None
        existing[name] = BITABLE_TEXT_TYPE
    return existing


def _tracking_fields(item: dict) -> dict[str, str]:
    return {
        "投递进度": sanitize_summary(item.get("application_status"), 256),
        "HR与面试反馈": sanitize_summary(item.get("hr_feedback"), 4000),
    }


def write_bitable_record(client, app_token: str, table_id: str, item: dict) -> tuple[str, str | None]:
    from lark_oapi.api.bitable.v1 import AppTableRecord, CreateAppTableRecordRequest

    field_types = ensure_bitable_fields(client, app_token, table_id)
    if field_types is None:
        return "FAILED", None

    decided_at = float(item["decided_at"])
    if field_types.get("决策时间") == 5:
        decided_value: int | str = int(decided_at * 1000)
    else:
        decided_value = datetime.fromtimestamp(decided_at, tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    round_value: int | str = (
        int(item["decision_round"]) if field_types.get("审批轮次") == 2 else str(item["decision_round"])
    )
    fields = {
        "岗位ID": item["job_id"],
        "岗位摘要": _card_summary(item.get("summary"), item["job_id"]),
        "审批结论": CHOICES.get(item["decision"], item["decision"]),
        "审批轮次": round_value,
        "决策时间": decided_value,
        "赛道A结论": _track(item, "a"),
        "赛道B结论": _track(item, "b"),
        "命中证据": ", ".join(item.get("evidence_badges", [])),
        **_tracking_fields(item),
    }
    record = AppTableRecord.builder().fields(fields).build()
    request = (CreateAppTableRecordRequest.builder()
               .app_token(app_token).table_id(table_id)
               .client_token(item["client_token"])
               .request_body(record).build())
    response = client.bitable.v1.app_table_record.create(request)
    if not response.success():
        print(f"飞书多维表格写入失败，错误码 {response.code}", flush=True)
        return "FAILED", None
    _VERIFIED_TABLES.setdefault(client, set()).add((app_token, table_id))
    remote_id = (response.data.record.record_id
                 if (response.data and response.data.record) else None)
    return ("SENT" if remote_id else "UNKNOWN"), remote_id


def update_bitable_record(client, app_token: str, table_id: str, item: dict) -> tuple[str, str | None]:
    from lark_oapi.api.bitable.v1 import AppTableRecord, UpdateAppTableRecordRequest

    # A legacy record can be the first operation after a worker restart.
    verified = _VERIFIED_TABLES.setdefault(client, set())
    target = (app_token, table_id)
    if target not in verified:
        if ensure_bitable_fields(client, app_token, table_id) is None:
            return "FAILED", None
        verified.add(target)

    record = AppTableRecord.builder().fields(_tracking_fields(item)).build()
    request = (UpdateAppTableRecordRequest.builder()
               .app_token(app_token).table_id(table_id).record_id(item["record_id"])
               .client_token(item["client_token"]).request_body(record).build())
    response = client.bitable.v1.app_table_record.update(request)
    if not response.success():
        verified.discard(target)
        print(f"飞书多维表格更新失败，错误码 {response.code}", flush=True)
        return "FAILED", None
    if not response.data or not response.data.record or response.data.record.record_id != item["record_id"]:
        return "UNKNOWN", None
    return "SENT", item["record_id"]


def toast(kind, text, card: dict | None = None):
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

    payload: dict = {"toast": {"type": kind, "content": text}}
    if card is not None:
        payload["card"] = {"type": "raw", "data": card}
    return P2CardActionTriggerResponse(payload)


class Worker:
    def __init__(self, api: httpx.Client, feishu, allowed, bitable: tuple[str, str] | None = None):
        self.api = api
        self.feishu = feishu
        self.allowed = allowed
        self.bitable = bitable
        self.wake = threading.Event()
        self._seen_lock = threading.Lock()
        self._seen_non_text: set[tuple[str, str]] = set()

    def handler(self):
        import lark_oapi as lark

        return (lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(self.on_message)
                .register_p2_card_action_trigger(self.on_card_action).build())

    def _mark_non_text_seen(self, tenant: str, message_id: str) -> bool:
        key = (tenant, message_id)
        with self._seen_lock:
            if key in self._seen_non_text:
                return False
            self._seen_non_text.add(key)
            return True

    def on_message(self, data):
        event = data.event
        if not event or not event.message or not event.sender:
            return
        msg, sender = event.message, event.sender
        if msg.chat_type != "p2p" or sender.sender_type != "user":
            return
        user = sender.sender_id.open_id if sender.sender_id else None
        tenant = sender.tenant_key or (data.header and data.header.tenant_key)
        if not msg.message_id or not tenant or user not in self.allowed:
            return
        if msg.message_type != "text":
            if self._mark_non_text_seen(tenant, msg.message_id):
                reply_text(self.feishu, msg.message_id, NON_TEXT_REPLY,
                           reply_uuid(tenant, msg.message_id))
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
        if job.get("duplicate_message"):
            return
        if job["status"] == "pending_content":
            reply_text(self.feishu, msg.message_id, PENDING_CONTENT_REPLY,
                       reply_uuid(tenant, msg.message_id))
            return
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
            decided = response.json()
        except httpx.HTTPError:
            return toast("error", "未取得确认，请核对本机状态后重试")
        print(f"已记录 · {CHOICES[decision]}", flush=True)
        self.wake.set()
        updated = settled_card_content(
            decided["job_id"],
            decided["decision_round"],
            decided.get("summary"),
            decision,
            url=decided.get("url"),
        )
        return toast("success", "已记录「" + CHOICES[decision] + "」", card=updated)

    def dispatch_card(self) -> bool:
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

    def dispatch_table_write(self) -> bool:
        return self._dispatch_table("table-writes", write_bitable_record, "写表")

    def dispatch_table_update(self) -> bool:
        return self._dispatch_table("table-updates", update_bitable_record, "更新进度")

    def _dispatch_table(self, queue, send, label) -> bool:
        if not self.bitable:
            return False
        item = self.api.post(f"/internal/{queue}/claim").raise_for_status().json()
        if not item:
            return False
        app_token, table_id = self.bitable
        try:
            status, remote_id = send(self.feishu, app_token, table_id, item)
        except Exception as exc:
            # An interrupted request may already have changed the remote table.
            print(f"{label}结果待核对 · {type(exc).__name__}", flush=True)
            status, remote_id = "UNKNOWN", None
        self.api.post(f"/internal/{queue}/{item['client_token']}/receipt", json={
            "status": status, "remote_id": remote_id,
        }).raise_for_status()
        print(f"{label} · {status}", flush=True)
        return True

    def dispatch_one(self) -> bool:
        if self.dispatch_card():
            return True
        return self.dispatch_table_write() or self.dispatch_table_update()

    def dispatch_loop(self):
        while True:
            try:
                if self.dispatch_one():
                    continue
            except httpx.HTTPError:
                print("未能连接本机服务或确认发件箱结果，请检查 FastAPI。", flush=True)
            self.wake.wait(2)
            self.wake.clear()


def hide_ws_url(record):
    # The SDK info message normally includes the full signed WebSocket URL.
    if "wss://" in record.getMessage():
        record.msg = "飞书长连接已建立" if "connected to " in record.getMessage() else "飞书长连接状态变化"
        record.args = ()
    return True


def main():
    allowed = allowed_ids()
    bitable = bitable_target()
    configure_direct()
    app_id, secret = (os.getenv(k, "").strip() for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"))
    if not app_id or not secret or not allowed:
        raise SystemExit("请在 .env 填写应用 ID、密钥和 FEISHU_ALLOWED_OPEN_IDS。空白名单全拒。")
    if not bitable:
        print("未配置多维表格环境变量，暂不消费写表任务。", flush=True)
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
    worker = Worker(api, client, allowed, bitable=bitable)
    threading.Thread(target=worker.dispatch_loop, daemon=True).start()
    print("正在直连飞书…", flush=True)
    try:
        lark.ws.Client(app_id, secret, event_handler=worker.handler(), log_level=lark.LogLevel.INFO).start()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
