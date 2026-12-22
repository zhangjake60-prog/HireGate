"""Run with uvicorn app.main:create_app --factory --host 127.0.0.1 --workers 1."""

import base64
from pathlib import Path
import secrets
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import config
from .jobs import Name, Submission
from .store import EVIDENCE_ID, JobReader, Store, public_text


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision_round: int = Field(strict=True, ge=1)
    open_id: Name
    decision: Literal["approved", "rejected"]


class Receipt(BaseModel):
    status: Literal["SENT", "FAILED", "UNKNOWN"]
    remote_id: Name | None = None


class Tracking(BaseModel):
    model_config = ConfigDict(extra="forbid")
    application_status: Name | None = None
    hr_feedback: str | None = Field(None, max_length=4000)


def create_app() -> FastAPI:
    allowed = config.allowed_ids()
    token = config.local_token(create=True)
    store = Store(config.DATA / "hiregate.sqlite3", allowed, call_limit=config.llm_call_limit())
    return build_api(store, token)


class JobFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["pending_content", "evaluating", "pending_approval", "approved", "rejected"] | None = None
    eval_status: Literal["SCORED", "HARD_REJECTED", "NEEDS_REVIEW_TECH_ERROR"] | None = None
    min_score: int | None = Field(None, ge=0, le=100)
    track: Literal["a", "b", "any"] = "any"
    cursor: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{11}$")
    limit: int = Field(20, ge=1, le=50)


class EvidenceFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_level: Literal["L0", "L1", "L2", "L3", "L4", "L5"] = "L0"
    evidence_id: str | None = Field(None, pattern=r"^EV-[0-9]{2}$")


def encode_cursor(position: int) -> str:
    return base64.urlsafe_b64encode(position.to_bytes(8, "big")).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None) -> int:
    if cursor is None:
        return 0
    position = int.from_bytes(base64.urlsafe_b64decode(cursor + "="), "big")
    if not 0 < position < 2**63 or encode_cursor(position) != cursor:
        raise HTTPException(422, "分页游标无效")
    return position


def profile_summary(profile: dict, filters: EvidenceFilters) -> dict:
    constraints = profile["owner_hard_constraints"]

    def pick(source, keys):
        return {k: public_text(source[k], 2000) if isinstance(source[k], str) else source[k]
                for k in keys if isinstance(source.get(k), (str, int))}

    public = pick(constraints, ("student_status", "formal_work_months_approx"))
    for key in ("target_cities", "target_tracks", "hard_exclusions"):
        public[key] = [public_text(s) for s in constraints.get(key, [])]
    public["education"] = pick(constraints.get("education", {}), ("degree", "major", "school_type"))
    public["salary_floor_cny_monthly"] = pick(constraints.get("salary_floor_cny_monthly", {}),
                                              ("entry_acceptable_min", "entry_acceptable_max", "note"))
    public["work_history_summary"] = [pick(job, ("period", "role", "org_type", "months"))
                                      for job in constraints.get("work_history_summary", [])]
    items = []
    for item in profile["evidence_items"]:
        eid, level = item["evidence_id"], item["level"]
        if not EVIDENCE_ID.fullmatch(eid) or (filters.evidence_id and eid != filters.evidence_id):
            continue
        if level not in ("L0", "L1", "L2", "L3", "L4", "L5") or level < filters.min_level:
            continue
        items.append({**pick(item, ("evidence_id", "category", "skill_name", "level", "canonical_statement")),
                      "forbidden_claims": [public_text(s) for s in item["forbidden_claims"]]})
    return {"profile_version": public_text(profile["profile_version"]), "owner_hard_constraints": public,
            "evidence_items": items}


def read_router(store: JobReader, token: str) -> APIRouter:

    def authorize(authorization: str = Header(default="")):
        if not token or not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "本机 API 令牌无效")

    api = APIRouter(dependencies=[Depends(authorize)])

    @api.get("/api/v1/jobs")
    def jobs(filters: Annotated[JobFilters, Query()]):
        items, position = store.list_jobs(**filters.model_dump(exclude={"cursor"}), after=decode_cursor(filters.cursor))
        return {"items": items, "next_cursor": encode_cursor(position) if position else None,
                "has_more": position is not None}

    @api.get("/api/v1/analytics/market")
    def market():
        return store.market()

    @api.get("/api/v1/profile/summary")
    def profile(filters: Annotated[EvidenceFilters, Query()]):
        return profile_summary(config.load_profile(), filters)

    return api


def offline_api(path: Path, token: str) -> FastAPI:
    """In-process export with only authenticated GET routes and no startup writes."""
    app = FastAPI()
    app.include_router(read_router(JobReader(path), token))
    return app


def build_api(store: Store, token: str) -> FastAPI:
    app = FastAPI(title="HireGate")
    api = read_router(store, token)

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
    def submit(data: Submission, background: BackgroundTasks):
        profile = config.profile_version()
        try:
            schedule = background.add_task if data.channel in ("feishu", "n8n") else None
            return store.submit(data, profile, schedule=schedule)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @api.get("/api/v1/jobs/{job_id}")
    def job(job_id: str, view: Literal["brief"] | None = None):
        return store.job_brief(job_id) if view else store.get_job(job_id)

    @api.patch("/api/v1/jobs/{job_id}/tracking")
    def tracking(job_id: str, data: Tracking):
        return store.update_tracking(job_id, data.application_status, data.hr_feedback)

    @api.get("/api/v1/tasks/{task_id}")
    def task(task_id: str, view: Literal["brief"] | None = None):
        return store.task_brief(task_id) if view else store.get_task(task_id)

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

    @api.post("/internal/table-updates/claim", include_in_schema=False)
    def claim_table_update():
        return store.take_table_update()

    @api.post("/internal/table-updates/{key}/receipt", include_in_schema=False)
    def table_update_receipt(key: str, data: Receipt):
        if not store.table_update_receipt(key, data.status, data.remote_id):
            raise HTTPException(409, "进度同步记录已处理或不存在")
        return {"ok": True}

    app.include_router(api)
    return app
