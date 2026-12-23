#!/bin/sh
''''exec "$(cd -- "$(dirname -- "$0")/.." && pwd)/.venv/bin/python" "$0" "$@" # '''
"""Chrome Native Messaging host for HireGate.

Supports two target modes via BRIDGE_TARGET_MODE:
- feishu_inbox (default): writes sanitized job records to Feishu Bitable inbox table.
- local_api: submits compatible payloads to local HireGate FastAPI endpoint.
"""

import json
import os
import struct
import sys
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import certifi
import httpx
from dotenv import dotenv_values

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MAX_INCOMING_BYTES = 4 * 1024 * 1024
MAX_OUTGOING_BYTES = 1024 * 1024

SENSITIVE_QUERY_KEYS = frozenset({
    "token",
    "ka",
    "lid",
    "securityid",
    "security_id",
    "encryptjobid",
    "expectid",
    "sessionid",
    "session_id",
    "ticket",
    "sign",
    "signature",
    "auth",
    "access_token",
    "csrf",
    "nonce",
    "traceid",
    "trace_id",
    "requestid",
    "request_id",
    "imscid",
    "spm",
    "from",
    "source",
    "channel",
    "scene",
    "pagetype",
    "gclid",
    "fbclid",
    "msclkid",
    "_t",
    "t",
    "timestamp",
    "show",
    "fromsearch",
    "labelwords",
    "refcode",
    "srccode",
    "preactionid",
    "ssidkey",
    "ssid",
    "actionid",
    "searchid",
    "search_id",
    "trackid",
    "track_id",
    "reqid",
    "req_id",
    "jobsource",
})
SENSITIVE_QUERY_PREFIXES = ("utm_", "d_", "sec_", "auth_", "token_", "lg_", "zp_")
ALLOWED_LEVELS = ("S", "A", "待定")
ORIGIN_SOURCE_ALIASES: dict[str, str] = {
    "boss": "boss",
    "boss直聘": "boss",
    "boss 直聘": "boss",
    "zhipin": "boss",
    "直聘": "boss",
    "liepin": "liepin",
    "猎聘": "liepin",
    "猎聘网": "liepin",
    "maimai": "maimai",
    "脉脉": "maimai",
    "lagou": "lagou",
    "拉勾": "lagou",
    "拉勾网": "lagou",
    "拉勾招聘": "lagou",
    "zhilian": "zhilian",
    "zhaopin": "zhilian",
    "智联": "zhilian",
    "智联招聘": "zhilian",
    "web": "web",
    "其他网页": "web",
    "其他": "web",
}

DEFAULT_INBOX_TABLE_NAME = "云端岗位收件箱"
DEFAULT_LOCAL_API_URL = "http://127.0.0.1:8000"
FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
HTTP_TIMEOUT_SECONDS = 15.0


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def encode_native_message(payload: dict[str, Any]) -> bytes:
    """Encode a dictionary into a Chrome Native Messaging framed byte string."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_OUTGOING_BYTES:
        raise ValueError("响应消息超过 Chrome Native Messaging 1 MiB 限制")
    return struct.pack("<I", len(body)) + body


def read_native_message(stream: BinaryIO) -> dict[str, Any] | None:
    """Read one Chrome Native Messaging frame from a binary stream.

    Returns None on clean EOF (0 header bytes). Raises ValueError on malformed frames.
    """
    header = _read_exact(stream, 4)
    if len(header) == 0:
        return None
    if len(header) < 4:
        raise ValueError("Native Messaging 消息头长度不足 4 字节")

    (length,) = struct.unpack("<I", header)
    if length == 0:
        raise ValueError("Native Messaging 消息长度不能为 0")
    if length > MAX_INCOMING_BYTES:
        raise ValueError(f"Native Messaging 消息体超过上限（{length} 字节）")

    body = _read_exact(stream, length)
    if len(body) != length:
        raise ValueError("Native Messaging 消息体被截断")

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Native Messaging 消息不是有效的 UTF-8 编码") from exc

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("Native Messaging 消息不是有效的 JSON") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Native Messaging 消息根节点必须为 JSON 对象")
    return parsed


def write_native_message(stream: BinaryIO, payload: dict[str, Any]) -> None:
    """Write one Chrome Native Messaging frame and flush the stream."""
    stream.write(encode_native_message(payload))
    stream.flush()


def sanitize_url(raw_url: str | None) -> str:
    """Validate and clean tracking/sensitive query parameters from a job URL."""
    if raw_url is None:
        return ""
    if not isinstance(raw_url, str):
        raise ValueError("岗位链接格式不合法，仅支持不含凭据的 http/https 链接")

    text = raw_url.strip()
    if not text:
        return ""

    try:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        hostname = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError("岗位链接格式不合法，仅支持不含凭据的 http/https 链接") from exc

    if (
        scheme not in ("http", "https")
        or not hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("岗位链接格式不合法，仅支持不含凭据的 http/https 链接")

    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and port != {"http": 80, "https": 443}[scheme]:
        netloc = f"{netloc}:{port}"

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in SENSITIVE_QUERY_KEYS
        and not k.lower().startswith(SENSITIVE_QUERY_PREFIXES)
    ]

    path = parts.path
    if len(path) > 1:
        path = path.rstrip("/") or "/"

    return urlunsplit((scheme, netloc, path, urlencode(filtered_query), ""))


def normalize_origin_source(value: str | None) -> str:
    """Normalize known recruitment platform names/aliases to canonical origin_source keys."""
    if value is None:
        return "web"
    if not isinstance(value, str):
        raise ValueError("来源平台（origin_source）必须为字符串")
    stripped = value.strip()
    if not stripped:
        return "web"
    return ORIGIN_SOURCE_ALIASES.get(stripped.lower(), stripped)


def _normalize_str_field(raw: Mapping[str, Any], key: str, label: str, default: str = "") -> str:
    value = raw.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{label}（{key}）必须为字符串")
    stripped = value.strip()
    return stripped if stripped else default


def validate_payload(raw: Any) -> dict[str, str]:
    """Normalize and validate an incoming job submission payload."""
    if not isinstance(raw, dict):
        raise ValueError("请求负载必须为 JSON 对象")

    title = _normalize_str_field(raw, "title", "岗位名称")
    company = _normalize_str_field(raw, "company", "公司名称")
    location = _normalize_str_field(raw, "location", "城市区域")
    salary = _normalize_str_field(raw, "salary", "薪资")
    level = _normalize_str_field(raw, "level", "级别", default="A")
    origin_source = normalize_origin_source(
        _normalize_str_field(raw, "origin_source", "来源平台", default="web")
    )
    raw_url = raw.get("url")
    if raw_url is not None and not isinstance(raw_url, str):
        raise ValueError("岗位链接（url）必须为字符串")
    url = sanitize_url(raw_url)
    text = _normalize_str_field(raw, "text", "JD原文")
    note = _normalize_str_field(raw, "note", "初筛备注")

    if not title:
        raise ValueError("岗位名称（title）不能为空")
    if len(title) > 256:
        raise ValueError("岗位名称（title）长度不能超过 256 个字符")
    if len(company) > 256:
        raise ValueError("公司名称（company）长度不能超过 256 个字符")
    if len(location) > 256:
        raise ValueError("城市区域（location）长度不能超过 256 个字符")
    if len(salary) > 128:
        raise ValueError("薪资（salary）长度不能超过 128 个字符")
    if level not in ALLOWED_LEVELS:
        raise ValueError("级别（level）仅支持 S、A、待定")
    if not origin_source or len(origin_source) > 256:
        raise ValueError("来源平台（origin_source）不能为空且长度不能超过 256 个字符")
    if len(url) > 4096:
        raise ValueError("岗位链接（url）长度不能超过 4096 个字符")
    if len(text) > 100000:
        raise ValueError("JD原文（text）长度不能超过 100000 个字符")
    if len(note) > 2000:
        raise ValueError("初筛备注（note）长度不能超过 2000 个字符")
    if not text and not url:
        raise ValueError("JD原文（text）和岗位链接（url）不能同时为空")

    return {
        "title": title,
        "company": company,
        "location": location,
        "salary": salary,
        "level": level,
        "origin_source": origin_source,
        "url": url,
        "text": text,
        "note": note,
    }


def load_config(
    repo_root: Path = REPO_ROOT,
    env_override: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Load configuration from .env + process environment, or an isolated env_override."""
    if env_override is not None:
        return {str(k): str(v) for k, v in env_override.items() if v is not None}

    merged: dict[str, str] = {}
    env_path = repo_root / ".env"
    if env_path.is_file():
        for key, value in dotenv_values(env_path, interpolate=False).items():
            if value is not None:
                merged[str(key)] = str(value)
    for key, value in os.environ.items():
        merged[str(key)] = str(value)
    return merged


def redact_secrets(message: str, secrets: Iterable[str]) -> str:
    """Replace any non-empty secret values (length >= 4) with [REDACTED]."""
    cleaned = message
    unique_secrets = sorted(
        {s for s in secrets if isinstance(s, str) and len(s) >= 4},
        key=len,
        reverse=True,
    )
    for secret in unique_secrets:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def build_feishu_fields(
    data: dict[str, str],
    field_types: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Map validated job data to exact Feishu inbox Bitable fields."""
    fields: dict[str, Any] = {
        "岗位名称": data["title"],
        "公司名称": data["company"],
        "城市区域": data["location"],
        "薪资": data["salary"],
        "级别": data["level"],
        "来源平台": data["origin_source"],
        "JD原文": data["text"],
        "初筛备注": data["note"],
    }
    if (field_types or {}).get("岗位链接") == 15:
        if data["url"]:
            fields["岗位链接"] = {"link": data["url"], "text": data["url"]}
    else:
        fields["岗位链接"] = data["url"]
    return fields


def build_local_api_payload(data: dict[str, str]) -> dict[str, Any]:
    """Build a payload strictly compatible with app.jobs.Submission."""
    text = data["text"]
    note = data["note"]
    if note and len(text) + len(note) + 20 <= 100000:
        note_line = f"[初筛备注({data['level']})] {note}"
        text = f"{text}\n\n{note_line}" if text else note_line

    return {
        "channel": "n8n",
        "origin_source": data["origin_source"],
        "url": data["url"] or None,
        "company": data["company"],
        "title": data["title"],
        "location": data["location"],
        "salary": data["salary"],
        "text": text,
    }


def _parse_json_response(response: httpx.Response, action: str) -> dict[str, Any]:
    if response.status_code >= 400:
        raise RuntimeError(f"{action}失败（HTTP {response.status_code}）：{response.text}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"{action}失败：响应不是有效的 JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{action}失败：响应格式异常")
    return payload


def _submit_feishu_inbox(
    data: dict[str, str],
    config: Mapping[str, str],
    secrets: list[str],
    client_factory: Callable[..., Any],
) -> dict[str, Any]:
    app_id = config.get("FEISHU_APP_ID", "").strip()
    app_secret = config.get("FEISHU_APP_SECRET", "").strip()
    app_token = config.get("FEISHU_BITABLE_APP_TOKEN", "").strip()
    table_id = config.get("FEISHU_INBOX_TABLE_ID", "").strip()
    table_name = config.get("FEISHU_INBOX_TABLE_NAME", "").strip() or DEFAULT_INBOX_TABLE_NAME

    secrets.extend(val for val in (app_id, app_secret, app_token) if val)

    missing = [
        key
        for key, val in (
            ("FEISHU_APP_ID", app_id),
            ("FEISHU_APP_SECRET", app_secret),
            ("FEISHU_BITABLE_APP_TOKEN", app_token),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(f"缺少飞书配置环境变量：{', '.join(missing)}")

    with client_factory(
        timeout=HTTP_TIMEOUT_SECONDS,
        trust_env=False,
        verify=certifi.where(),
    ) as client:
        token_resp = client.post(
            f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
        )
        token_json = _parse_json_response(token_resp, "获取飞书访问令牌")
        if token_json.get("code") != 0:
            raise RuntimeError(
                f"获取飞书访问令牌失败（code={token_json.get('code')}）：{token_json.get('msg', '')}"
            )
        tenant_token = str(token_json.get("tenant_access_token") or "").strip()
        if not tenant_token:
            raise RuntimeError("飞书未返回有效的 tenant_access_token")
        secrets.append(tenant_token)

        auth_headers = {"Authorization": f"Bearer {tenant_token}"}

        if not table_id:
            page_token = ""
            while True:
                params: dict[str, Any] = {"page_size": 100}
                if page_token:
                    params["page_token"] = page_token
                tables_resp = client.get(
                    f"{FEISHU_API_BASE}/bitable/v1/apps/{app_token}/tables",
                    headers=auth_headers,
                    params=params,
                )
                tables_json = _parse_json_response(tables_resp, "查询飞书多维表格列表")
                if tables_json.get("code") != 0:
                    raise RuntimeError(
                        f"查询飞书多维表格列表失败（code={tables_json.get('code')}）：{tables_json.get('msg', '')}"
                    )
                table_data = tables_json.get("data") or {}
                for item in table_data.get("items") or []:
                    if isinstance(item, dict) and item.get("name") == table_name:
                        table_id = str(item.get("table_id") or "").strip()
                        break
                if table_id:
                    break
                if not table_data.get("has_more") or not table_data.get("page_token"):
                    break
                page_token = str(table_data["page_token"])

            if not table_id:
                raise RuntimeError(f"未在飞书多维表格中找到收件箱数据表：{table_name}")

        field_types: dict[str, int] = {}
        try:
            fields_resp = client.get(
                f"{FEISHU_API_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
                headers=auth_headers,
                params={"page_size": 100},
            )
            if fields_resp.status_code < 400:
                fields_json = fields_resp.json()
                if isinstance(fields_json, dict) and fields_json.get("code") == 0:
                    items = (fields_json.get("data") or {}).get("items") or []
                    field_types = {
                        str(item["field_name"]): int(item["type"])
                        for item in items
                        if isinstance(item, dict)
                        and isinstance(item.get("field_name"), str)
                        and isinstance(item.get("type"), int)
                    }
        except (httpx.HTTPError, ValueError, TypeError):
            field_types = {}

        record_fields = build_feishu_fields(data, field_types)
        create_resp = client.post(
            f"{FEISHU_API_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}/records",
            headers=auth_headers,
            json={"fields": record_fields},
        )
        create_json = _parse_json_response(create_resp, "写入飞书收件箱记录")
        if create_json.get("code") != 0:
            raise RuntimeError(
                f"写入飞书收件箱记录失败（code={create_json.get('code')}）：{create_json.get('msg', '')}"
            )
        create_data = create_json.get("data") or {}
        record_obj = create_data.get("record") if isinstance(create_data, dict) else None
        record_id = (
            (record_obj.get("record_id") if isinstance(record_obj, dict) else None)
            or (create_data.get("record_id") if isinstance(create_data, dict) else None)
        )
        if not record_id:
            raise RuntimeError("飞书未返回有效的 record_id")

    return {
        "ok": True,
        "mode": "feishu_inbox",
        "record_id": str(record_id),
    }


def _submit_local_api(
    data: dict[str, str],
    config: Mapping[str, str],
    repo_root: Path,
    secrets: list[str],
    client_factory: Callable[..., Any],
) -> dict[str, Any]:
    token_path = repo_root / "data" / "api.token"
    if not token_path.is_file():
        raise RuntimeError("未找到本机 API 令牌文件（data/api.token）")
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError("读取本机 API 令牌失败") from exc
    if not token:
        raise RuntimeError("本机 API 令牌为空（data/api.token）")
    secrets.append(token)

    base_url = (config.get("LOCAL_API_URL", "").strip() or DEFAULT_LOCAL_API_URL).rstrip("/")
    payload = build_local_api_payload(data)

    with client_factory(timeout=HTTP_TIMEOUT_SECONDS, trust_env=False) as client:
        resp = client.post(
            f"{base_url}/api/v1/jobs/submit",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        resp_json = _parse_json_response(resp, "提交岗位到本机 API")

    job_id = resp_json.get("job_id") or resp_json.get("record_id") or resp_json.get("id")
    if not job_id:
        raise RuntimeError("本机 API 未返回有效的 job_id")

    return {
        "ok": True,
        "mode": "local_api",
        "record_id": str(job_id),
        "job_id": str(job_id),
    }


def process_request(
    raw_payload: Any,
    *,
    repo_root: Path = REPO_ROOT,
    env_override: Mapping[str, str] | None = None,
    client_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Validate and dispatch a single Native Messaging request with secret redaction."""
    secrets: list[str] = []
    try:
        data = validate_payload(raw_payload)
        config = load_config(repo_root=repo_root, env_override=env_override)
        for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_BITABLE_APP_TOKEN"):
            val = config.get(key, "").strip()
            if val:
                secrets.append(val)

        mode = config.get("BRIDGE_TARGET_MODE", "").strip() or "feishu_inbox"
        factory = client_factory if client_factory is not None else httpx.Client

        if mode == "feishu_inbox":
            return _submit_feishu_inbox(data, config, secrets, factory)
        if mode == "local_api":
            return _submit_local_api(data, config, repo_root, secrets, factory)
        raise ValueError(f"不支持的 BRIDGE_TARGET_MODE：{mode}")
    except Exception as exc:
        return {
            "ok": False,
            "error": redact_secrets(str(exc), secrets),
        }


def run_once(
    stdin_stream: BinaryIO | None = None,
    stdout_stream: BinaryIO | None = None,
    *,
    repo_root: Path = REPO_ROOT,
    env_override: Mapping[str, str] | None = None,
    client_factory: Callable[..., Any] | None = None,
) -> bool:
    """Read one Native Messaging request, process it, and write one framed response."""
    in_stream = stdin_stream if stdin_stream is not None else sys.stdin.buffer
    out_stream = stdout_stream if stdout_stream is not None else sys.stdout.buffer

    try:
        raw_payload = read_native_message(in_stream)
    except ValueError as exc:
        write_native_message(out_stream, {"ok": False, "error": str(exc)})
        return True

    if raw_payload is None:
        return False

    response = process_request(
        raw_payload,
        repo_root=repo_root,
        env_override=env_override,
        client_factory=client_factory,
    )
    write_native_message(out_stream, response)
    return True


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--check-env" in args:
        print(json.dumps({"ok": True, "python": sys.executable}, ensure_ascii=False))
        return 0

    while run_once():
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
