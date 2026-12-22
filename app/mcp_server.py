"""Read-only HireGate tools. Run with python -m app.mcp_server."""

import re
from typing import Annotated, Any, Literal

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, ValidationError, validate_call

from . import config


class ReadOnlyMCP(FastMCP):
    async def call_tool(self, name, arguments):
        # FastMCP normally drops unknown fields. Reject them before dispatch, including owner_id.
        tool = self._tool_manager.get_tool(name)
        if not tool:
            raise ToolError("没有此工具")
        try:
            tool.fn_metadata.arg_model.model_validate(arguments, strict=True, extra="forbid")
        except ValidationError:
            raise ToolError("工具参数无效，请核对参数名称、类型和取值范围") from None
        return await super().call_tool(name, arguments)


mcp = ReadOnlyMCP("HireGate", log_level="WARNING")
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
JobID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
JobStatus = Literal["pending_content", "evaluating", "pending_approval", "approved", "rejected"]
EvalStatus = Literal["SCORED", "HARD_REJECTED", "NEEDS_REVIEW_TECH_ERROR"]
Cursor = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{11}$")]
Score = Annotated[int, Field(strict=True, ge=0, le=100)]
EvidenceID = Annotated[str, Field(pattern=r"^EV-[0-9]{2}$")]


async def _get(path: str, **params) -> dict[str, Any]:
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/?", config.API_URL):
        raise ToolError("仅允许访问本机 HireGate 服务")
    try:
        headers = {"Authorization": f"Bearer {config.local_token()}"}
        async with httpx.AsyncClient(base_url=config.API_URL, trust_env=False, headers=headers,
                                     follow_redirects=False, timeout=httpx.Timeout(10, connect=2)) as api:
            response = await api.get("/api/v1/" + path, params={k: v for k, v in params.items() if v is not None})
            response.raise_for_status()
            result = response.json()
    except httpx.HTTPStatusError as exc:
        errors = {401: "本机 API 令牌无效", 404: "找不到岗位或当前评估", 422: "查询参数或游标无效"}
        raise ToolError(errors.get(exc.response.status_code, "本机 API 查询失败")) from None
    except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL):
        raise ToolError("无法读取本机 FastAPI，请检查服务和本机令牌") from None
    if not isinstance(result, dict):
        raise ToolError("本机 API 返回格式无效")
    return result


@mcp.tool(annotations=READ_ONLY)
@validate_call
async def list_jobs(
    status: JobStatus | None = None, eval_status: EvalStatus | None = None,
    min_score: Score | None = None, track: Literal["a", "b", "any"] = "any",
    cursor: Cursor | None = None, limit: Annotated[int, Field(strict=True, ge=1, le=50)] = 10,
) -> dict[str, Any]:
    """查询脱敏岗位。沿用筛选条件并传入上页 next_cursor 继续，无需保持会话。"""
    return await _get("jobs", status=status, eval_status=eval_status, min_score=min_score,
                      track=track, cursor=cursor, limit=limit)


@mcp.tool(annotations=READ_ONLY)
@validate_call
async def get_job_brief(job_id: JobID) -> dict[str, Any]:
    """按列表中的 job_id 查看当前双赛道结论、L2 以上证据、维度状态、风险和投递反馈。"""
    job = await _get(f"jobs/{job_id}", view="brief")
    # Older servers ignore view=brief. Stop before asking one for the full evaluation.
    if "job_key" in job:
        raise ToolError("请先重启已更新的本机 FastAPI")
    task = {}
    if task_id := job.get("task_id"):
        if not re.fullmatch(r"[a-f0-9]{32}", task_id):
            raise ToolError("评估编号无效")
        task = await _get(f"tasks/{task_id}", view="brief")
        if task.get("job_id") != job_id or "result" in task:
            raise ToolError("评估与岗位不一致，请重新查询")
    return {
        "job_id": job_id, "status": job["status"], "application_status": job["application_status"],
        "hr_feedback": job["hr_feedback"], "eval_status": task.get("eval_status"),
        **{k: task.get(k) for k in ("track_a_score", "track_b_score", "track_a_decision", "track_b_decision")},
        "dimensions": task.get("dimensions", []), "evidence_badges": task.get("evidence_badges", []),
        "card_risk_line": task.get("card_risk_line", ""), "pitch_angles": task.get("pitch_angles", []),
    }


@mcp.tool(annotations=READ_ONLY)
async def analyze_hangzhou_market() -> dict[str, Any]:
    """汇总本机岗位、双赛道决策、证据命中、能力缺口、封顶和预筛拒绝原因。"""
    return await _get("analytics/market")


@mcp.tool(annotations=READ_ONLY)
async def list_hidden_ai_titles() -> dict[str, Any]:
    """列出非传统技术职称中值得复核的岗位，按实际标题推荐搜索词。"""
    roles = (await _get("analytics/market"))["hidden_ai_roles"]
    keywords = {}
    for role in roles:
        title = role["title"]
        keywords[title] = None
        for match in re.findall(r"Agent|FDE|智能体|工作流|解决方案|产品经理|实施顾问|AI\s*产品|应用工程师", title, re.I):
            keywords[match] = None
    return {"hidden_ai_roles": roles, "recommended_search_keywords": list(keywords)}


@mcp.tool(annotations=READ_ONLY)
@validate_call
async def get_candidate_evidence(min_level: Literal["L0", "L1", "L2", "L3", "L4", "L5"] = "L0",
                                 evidence_id: EvidenceID | None = None) -> dict[str, Any]:
    """按当前实际等级和证据编号查询事实、硬约束及禁止宣称的内容。"""
    return await _get("profile/summary", min_level=min_level, evidence_id=evidence_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
