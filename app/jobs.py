"""Input and deterministic job identity. Keep submitted text untouched in SQLite."""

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


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: Name = Field(default_factory=lambda: uuid4().hex)
    tenant: Name = "local"
    channel: Literal["local", "feishu"] = "local"
    origin_source: Name = "unknown"
    source_job_id: Name | None = Field(None, validation_alias=AliasChoices("source_job_id", "job_id"))
    url: str | None = Field(None, max_length=4096)
    company: str = Field("", max_length=256)
    title: str = Field("", max_length=256)
    location: str = Field("", max_length=256)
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

    prose = URL.sub(" ", body).strip()
    letters = sum(c.isalnum() for c in prose)
    has_job_language = re.search(
        r"负责|职责|工作内容|任职|要求|岗位描述|经验|能力|熟悉|掌握|"
        r"responsibilit|requirement|experience|you will", prose, re.I,
    )
    complete = (s.is_complete is not False and letters >= 24
                and not TRUNCATED.search(prose) and bool(has_job_language))
    return key, url, digest, complete
