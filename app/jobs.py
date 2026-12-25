"""Input and deterministic job identity. Keep submitted text untouched in SQLite."""

from collections.abc import Callable
import hashlib
import json
import re
import unicodedata
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StringConstraints

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
URL = re.compile(r"(?i)(?:https?://|www\.)[^\s<>,;()，。；、！【】（）]+")
TRUNCATED = re.compile(
    r"(?:待补(?:充|正文)?|内容不全|已截断|展开全文|查看全文|内容省略|见链接|见原文|"
    r"岗位职责|岗位要求|任职要求|任职资格|工作内容|职责:|要求:|\.{3,}|…+)\s*[:。.!]*$"
)
CONTACT_UNAMBIGUOUS = re.compile(
    r"(?i)(?:联系人|联络人|招聘负责人|投递联系|咨询联系|联系电话|联系方式|"
    r"手机号|手机号码|微信号|投递邮箱|简历邮箱|简历投递|投递方式|qq号)\s*[：:=]?\s*[^\n。！？；;，,]*"
)
CONTACT_LABELED = re.compile(
    r"(?i)(?:电话|座机|手机|微信|wechat|vx|qq|邮箱|e-?mail)"
    r"(?:\s*[：:=]\s*[^\n。！？；;，,]*|\s+[A-Za-z0-9_.+-@]{5,})"
)
SENSITIVE = re.compile(
    r"(?i)(?:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|"
    r"(?<![A-Za-z0-9])(?:\+?86[-\s]?)?1[3-9]\d{9}(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])0\d{2,3}[-\s]?\d{7,8}(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])\d{17}[\dXx](?![A-Za-z0-9])|"
    r"\b(?:ou|on|oc|cli|app|tbl|bascn|sk|pk|ghp|xoxb|xoxp)[-_][A-Za-z0-9_-]{3,}\b|"
    r"\bbearer\s+\S+|"
    r"\b(?:client_token|token|secret|api[_-]?key|password|passwd|app_secret)\s*[：:=]\s*\S+)"
)
DIVIDER = re.compile(r"^[\s\-_=*~·•#]+$")
METADATA_LINE = re.compile(
    r"^[ \t*-]*(?:公司名称|公司|企业名称|岗位名称|职位名称|岗位|职位|"
    r"薪资(?:范围)?|月薪|工资|待遇|工作地(?:点)?|办公地点|工作城市|工作地址|"
    r"办公地址|所在城市|城市|base|招聘来源|原招聘来源|来源|链接|原始链接)[ \t]*[:：].*$",
    re.I,
)
SUMMARY_MAX_LEN = 120


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: Name = Field(default_factory=lambda: uuid4().hex)
    tenant: Name = "local"
    channel: Literal["local", "feishu", "n8n"] = "local"
    origin_source: Name = "unknown"
    source_job_id: Name | None = Field(None, validation_alias=AliasChoices("source_job_id", "job_id"))
    url: str | None = Field(None, max_length=4096)
    company: str = Field("", max_length=256)
    title: str = Field("", max_length=256)
    location: str = Field("", max_length=256)
    salary: str = Field("", max_length=128)
    text: str = Field("", max_length=100000, validation_alias=AliasChoices("text", "jd_text"))
    is_complete: bool | None = None
    sender_open_id: Name | None = None
    reopen: bool = False


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def canonical_url(url: str) -> str:
    if url.lower().startswith("www."):
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("岗位链接须为 http(s) 地址")
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    if parts.port and parts.port != {"http": 80, "https": 443}[parts.scheme]:
        host += f":{parts.port}"
    params = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                    if not k.lower().startswith("utm_") and k.lower() not in {"gclid", "fbclid"})
    return urlunsplit((parts.scheme, host, parts.path.rstrip("/"), urlencode(params), ""))


def safe_http_url(url: str | None) -> str:
    """Return a trimmed http(s) URL without whitespace, control chars, or embedded credentials."""
    if not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return raw


def identify(s: Submission) -> tuple[str, str, str, bool]:
    body = normalize(s.text)
    urls = URL.findall(body)
    link = (s.url or "").strip()
    if not link and len(urls) == 1:
        link = urls[0].rstrip(".,;!?)")
    url = canonical_url(link) if link else ""
    if not (body or url or s.source_job_id or s.title.strip()):
        raise ValueError("请提交岗位正文、链接、职位名或来源 ID")

    # Ignore tracking parameters in pasted JD links as well as the source URL.
    if url and len(urls) == 1 and urls[0].rstrip(".,;!?)") == link:
        body = body.replace(link, url)
    fields = [normalize(v) for v in (s.company, s.title, s.location)] + [body]
    digest = hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()
    key = ("id:" + s.source_job_id if s.source_job_id else
           "url:" + url if url else "fp:" + digest)
    if s.salary.strip():  # Salary changes the evaluation but not the M1 job identity.
        digest = hashlib.sha256((digest + normalize(s.salary)).encode()).hexdigest()

    prose = URL.sub(" ", body).strip()
    letters = sum(c.isalnum() for c in prose)
    has_job_language = re.search(
        r"负责|职责|工作内容|任职|要求|岗位描述|经验|能力|熟悉|掌握|"
        r"responsibilit|requirement|experience|you will", prose, re.I,
    )
    complete = (s.is_complete is not False and letters >= 24
                and not TRUNCATED.search(prose) and bool(has_job_language))
    return key, url, digest, complete


def redact(text: str) -> str:
    """Remove contact details and credentials without merging JD sections."""
    cleaned = URL.sub(" ", text or "")
    cleaned = CONTACT_UNAMBIGUOUS.sub(" ", cleaned)
    cleaned = CONTACT_LABELED.sub(" ", cleaned)
    return SENSITIVE.sub(" ", cleaned)


def sanitize_summary(text: str, max_len: int = SUMMARY_MAX_LEN) -> str:
    """Strip URLs, contact PII and credential patterns, keeping job-side text within max_len."""
    cleaned = redact(text)
    # Clean leftover empty punctuation clusters left by stripped clauses.
    cleaned = re.sub(r"[，,、;；]\s*(?=[。！？!?]|$)", "", cleaned)
    cleaned = re.sub(r"([。！？!?])(?:\s*[，,、;；。！？!?])+", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n，,、;；:：|｜")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max(1, max_len - 1)].rstrip(" \t，,、;；:：|｜") + "…"
    return cleaned


def job_summary(company: str = "", title: str = "", location: str = "", jd_text: str = "",
                max_len: int = SUMMARY_MAX_LEN) -> str:
    """Build a desensitized job summary from structured fields and/or the opening lines of jd_text."""
    header_parts = [sanitize_summary(part, max_len) for part in (title, company, location)]
    header = " · ".join(p for p in header_parts if p)

    lines: list[str] = []
    budget = 0
    for raw_line in (jd_text or "").splitlines():
        stripped = raw_line.strip()
        if not stripped or DIVIDER.match(stripped):
            continue
        piece = sanitize_summary(stripped, max_len)
        if not piece:
            continue
        lines.append(piece)
        budget += len(piece) + 1
        if budget >= max_len + 16:
            break
    snippet = "｜".join(lines)

    if header and snippet:
        combined = snippet if snippet.startswith(header) else f"{header}｜{snippet}"
    else:
        combined = header or snippet
    return sanitize_summary(combined, max_len) or "岗位待审（正文已脱敏）"


def trim_summary_lines(lines: list[str], *, max_items: int = 3, max_total: int = 120) -> list[str]:
    """Keep up to max_items non-empty lines whose newline-joined length stays within max_total."""
    kept: list[str] = []
    used = 0
    for line in lines:
        if len(kept) >= max_items:
            break
        sep = 1 if kept else 0
        remaining = max_total - used - sep
        if remaining <= 0 or (kept and remaining < 6):
            break
        piece = sanitize_summary(line, remaining) if len(line) > remaining else line
        if not piece:
            continue
        kept.append(piece)
        used += sep + len(piece)
    return kept


def fallback_job_summary(
    jd_text: str,
    max_len: int = 140,
    *,
    cleaner: Callable[[str, int], str] = sanitize_summary,
) -> str:
    """Extract a compact duties summary from jd_text, skipping pure dividers and metadata headers."""
    if not isinstance(jd_text, str) or not jd_text.strip():
        return ""
    substantive: list[str] = []
    fallback: list[str] = []
    for raw_line in jd_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or DIVIDER.match(stripped):
            continue
        cleaned = cleaner(stripped, max_len)
        if not cleaned:
            continue
        fallback.append(cleaned)
        if not METADATA_LINE.match(stripped):
            substantive.append(cleaned)
    chosen = substantive or fallback
    return cleaner(" ".join(chosen), max_len) if chosen else ""
