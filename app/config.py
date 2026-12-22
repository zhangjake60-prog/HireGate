"""Local configuration shared by the API and the thin Feishu adapter."""

import json
import os
from pathlib import Path
import secrets

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
TOKEN_FILE = DATA / "api.token"
API_URL = "http://127.0.0.1:8000"


class LLMConfig(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)
    base_url: str = Field(default="https://api.deepseek.com", pattern=r"^https?://[^\s/?#]+")
    api_key: str = Field(default="", repr=False)
    model: str = Field(default="deepseek-flash", min_length=1)
    timeout_seconds: float = Field(default=60, gt=0)
    temperature: float = Field(default=0.0, ge=0, le=2)


def llm_config() -> LLMConfig:
    load_dotenv(ROOT / ".env", interpolate=False)
    return LLMConfig(**{key: os.environ[env] for key in LLMConfig.model_fields
                        if (env := "LLM_" + key.upper()) in os.environ})


def llm_call_limit() -> int | None:
    load_dotenv(ROOT / ".env", interpolate=False)
    raw = os.getenv("LLM_BUDGET_CALLS")
    if raw is None:
        return None  # Preserve an existing ledger if no ceiling is configured.
    return int(raw) if raw.isdecimal() and len(raw) <= 9 else 0


def allowed_ids() -> frozenset[str]:
    load_dotenv(ROOT / ".env", interpolate=False)
    raw = os.getenv("FEISHU_ALLOWED_OPEN_IDS", "")
    return frozenset(s.strip() for s in raw.split(",") if s.strip())


def bitable_target() -> tuple[str, str] | None:
    load_dotenv(ROOT / ".env", interpolate=False)
    app_token = os.getenv("FEISHU_BITABLE_APP_TOKEN", "").strip()
    table_id = os.getenv("FEISHU_BITABLE_TABLE_ID", "").strip()
    if app_token and table_id:
        return app_token, table_id
    return None


def load_profile() -> dict:
    return json.loads((ROOT / "profile_facts.json").read_text(encoding="utf-8"))


def profile_version() -> str:
    version = load_profile()["profile_version"].strip()
    if not version:
        raise ValueError("profile_version 不能为空")
    return version


def local_token(*, create: bool = False) -> str:
    # Only the API generates this key. Never pass the Feishu secret over loopback.
    if create:
        DATA.mkdir(mode=0o700, exist_ok=True)
        if not TOKEN_FILE.exists():
            fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as f:
                f.write(secrets.token_urlsafe(32))
    token = TOKEN_FILE.read_text(encoding="ascii").strip()
    if not token:
        raise ValueError("本机 API 令牌为空")
    return token
