"""Run with uvicorn app.main:create_app --factory --host 127.0.0.1 --workers 1."""

import secrets
import sqlite3
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import config
from .jobs import Name, Submission
from .store import Store


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision_round: int = Field(strict=True, ge=1)
    open_id: Name
    decision: Literal["approved", "rejected"]


class Receipt(BaseModel):
    status: Literal["SENT", "FAILED", "UNKNOWN"]
    remote_id: Name | None = None


def create_app() -> FastAPI:
    allowed = config.allowed_ids()
    token = config.local_token(create=True)
    store = Store(config.DATA / "hiregate.sqlite3", allowed)
    return build_api(store, token)


def build_api(store: Store, token: str) -> FastAPI:
    app = FastAPI(title="HireGate")

    def authorize(authorization: str = Header(default="")):
        if not token or not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "本机 API 令牌无效")

    api = APIRouter(dependencies=[Depends(authorize)])

    @app.exception_handler(sqlite3.OperationalError)
    async def sqlite_error(request: Request, exc: sqlite3.OperationalError):
        if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return JSONResponse({"detail": "数据库忙，请重试"}, status_code=503)
        raise exc

    @app.exception_handler(PermissionError)
    async def denied(request: Request, exc: PermissionError):
        return JSONResponse({"detail": "无操作权限"}, status_code=403)

    @app.exception_handler(LookupError)
    async def missing(request: Request, exc: LookupError):
        return JSONResponse({"detail": "未找到记录"}, status_code=404)

    @app.get("/health")
    def health():
        with store.transaction() as db:
            db.execute("SELECT 1 FROM jobs LIMIT 1")
        return {"status": "ok"}

    @api.post("/api/v1/jobs/submit")
    def submit(data: Submission):
        profile = config.profile_version()
        try:
            return store.submit(data, profile)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @api.get("/api/v1/jobs/{job_id}")
    def job(job_id: str):
        return store.get_job(job_id)

    @api.get("/api/v1/tasks/{task_id}")
    def task(task_id: str):
        return store.get_task(task_id)

    @api.post("/api/v1/approvals/{approval_id}/decide")
    def decide(approval_id: str, data: Decision):
        result = store.decide(approval_id, data.decision_round, data.open_id, data.decision)
        if not result:
            raise HTTPException(409, "卡片已失效或已处理")
        return result

    # Worker-only operations. A card is durably claimed before any external I/O.
    @api.post("/internal/cards/claim", include_in_schema=False)
    def claim_card():
        return store.take_card()

    @api.post("/internal/cards/{key}/receipt", include_in_schema=False)
    def receipt(key: str, data: Receipt):
        if not store.card_receipt(key, data.status, data.remote_id):
            raise HTTPException(409, "发卡记录已处理或不存在")
        return {"ok": True}

    @api.post("/internal/table-writes/claim", include_in_schema=False)
    def claim_table_write():
        return store.take_table_write()

    @api.post("/internal/table-writes/{key}/receipt", include_in_schema=False)
    def table_write_receipt(key: str, data: Receipt):
        if not store.table_write_receipt(key, data.status, data.remote_id):
            raise HTTPException(409, "写表记录已处理或不存在")
        return {"ok": True}

    app.include_router(api)
    return app
