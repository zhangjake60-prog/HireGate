"""Local configuration shared by the API and the thin Feishu adapter."""

import json
import os
from pathlib import Path
import secrets

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
TOKEN_FILE = DATA / "api.token"
API_URL = "http://127.0.0.1:8000"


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


def profile_version() -> str:
    profile = json.loads((ROOT / "profile_facts.json").read_text(encoding="utf-8"))
    version = profile["profile_version"].strip()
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
