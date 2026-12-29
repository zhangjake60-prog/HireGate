import ast
import asyncio
import json
from pathlib import Path
import socket
import sys

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
import pytest

from app import config, matcher, mcp_server
from scripts.run_calibration import mock_extraction

TOOLS = {"list_jobs", "get_job_brief", "analyze_hangzhou_market", "list_hidden_ai_titles", "get_candidate_evidence"}
TEXT = "负责杭州企业工作流设计，要求熟悉业务调研、模型接入、性能验收和客户交付全过程。"
SECRET = "HR：王小明，手机：13912345678，邮箱 hr@example.org。内部ou_private 密钥sk-private https://test.invalid/flag"


def test_no_direct_database_or_write_client():
    tree = ast.parse(Path(mcp_server.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(a.name.split(".")[0] != "sqlite3" and a.name not in {"app.store", "app.main"}
                       for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in {"sqlite3", "store", "main"}
            assert node.module not in {"app.store", "app.main"}
            assert not any(a.name in {"store", "main", "sqlite3"} for a in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not any(marker in node.value.lower() for marker in (".sqlite", ".db", "sqlite3"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"post", "patch", "delete", "put", "write_text", "write_bytes"}


def test_stdio_command_and_registration():
    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "app.mcp_server"], cwd=str(config.ROOT))
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            tools = (await client.list_tools()).tools
            assert {t.name for t in tools} == TOOLS and len(tools) == 5
            for tool in tools:
                assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
                assert tool.outputSchema["type"] == "object"
            result = await client.call_tool("list_jobs", {"owner_id": "other"})
            assert result.isError and "参数无效" in result.content[0].text

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_stdio_client_resumes_against_loopback_in_fresh_process(api, tmp_path):
    ids = [api.post("/api/v1/jobs/submit", json={"title": title, "text": TEXT}).raise_for_status().json()["job_id"]
           for title in ("企业工作流顾问", "企业智能助手产品经理")]
    token = tmp_path / "api.token"
    token.write_text("local-test-token", encoding="ascii")
    # Only redirect the subprocess to the isolated fixture port and token file.
    entry = ("import runpy, sys\nfrom pathlib import Path\nfrom app import config\n"
             "config.API_URL = sys.argv[1]\nconfig.TOKEN_FILE = Path(sys.argv[2])\n"
             "runpy.run_module('app.mcp_server', run_name='__main__')")
    params = StdioServerParameters(command=sys.executable, args=["-c", entry, str(api.base_url), str(token)],
                                  cwd=str(config.ROOT))

    async def session(calls):
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            replies = {}
            for name, args in calls.items():
                result = await client.call_tool(name, args)
                assert not result.isError and isinstance(result.structuredContent, dict)
                replies[name] = result.structuredContent
            return replies

    async def run():
        first = (await session({"list_jobs": {"limit": 1}}))["list_jobs"]
        assert first["items"][0]["job_id"] == ids[0]
        resumed = await session({
            "list_jobs": {"limit": 1, "cursor": first["next_cursor"]}, "get_job_brief": {"job_id": ids[0]},
            "get_candidate_evidence": {"evidence_id": "EV-11"}, "analyze_hangzhou_market": {}, "list_hidden_ai_titles": {},
        })
        assert resumed["list_jobs"]["items"][0]["job_id"] == ids[1] and not resumed["list_jobs"]["has_more"]
        assert resumed["get_job_brief"]["eval_status"] == matcher.TECH_ERROR
        assert resumed["get_candidate_evidence"]["evidence_items"][0]["level"] == "L2"
        assert resumed["analyze_hangzhou_market"]["totals"]["jobs"] == 2
        assert resumed["list_hidden_ai_titles"]["hidden_ai_roles"] == []

    asyncio.run(asyncio.wait_for(run(), timeout=20))


def test_all_tools_use_real_authenticated_gets(api, store, tmp_path, monkeypatch):
    base_profile = config.load_profile()
    profile_with_l1 = {
        **base_profile,
        "evidence_items": [
            *base_profile["evidence_items"],
            {"evidence_id": "EV-21", "category": "测试", "skill_name": "概念项", "level": "L1",
             "canonical_statement": "仅概念。", "forbidden_claims": []},
        ],
    }
    monkeypatch.setattr(config, "load_profile", lambda: profile_with_l1)

    def extract(job, profile, cfg):
        sample = json.loads(mock_extraction(job.text, profile))
        sample["evidence_ids"].append("EV-21")
        sample["watch_note"] = "核对交付年限，HR：王小明，13912345678"
        return json.dumps(sample, ensure_ascii=False)

    monkeypatch.setattr(config, "llm_config", lambda: config.LLMConfig(api_key="test-key"))
    monkeypatch.setattr(matcher, "request_extraction", extract)
    job = api.post("/api/v1/jobs/submit", json={"text": TEXT, "title": "企业 Agent 产品经理",
                   "url": "https://test.invalid/flag?token=private", "salary": "15-20K"}).raise_for_status().json()
    pending = api.post("/api/v1/jobs/submit", json={"title": "待补充岗位"}).raise_for_status().json()
    jid = job["job_id"]
    store.update_tracking(jid, "已投递", "周三面试。" + SECRET)
    before = store.path.read_bytes()
    token_path = tmp_path / "test.token"
    token_path.write_text("local-test-token\n")
    monkeypatch.setattr(config, "TOKEN_FILE", token_path)
    monkeypatch.setattr(config, "API_URL", str(api.base_url))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    calls = []
    original = httpx.AsyncClient.send

    async def observe(self, request, **kwargs):
        assert request.method == "GET" and request.url.host == "127.0.0.1" and self.trust_env is False
        assert request.headers["authorization"] == "Bearer local-test-token"
        calls.append((request.url.path, dict(request.url.params)))
        return await original(self, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", observe)

    async def call(name, **args):
        content, obj = await mcp_server.mcp.call_tool(name, args)
        assert isinstance(obj, dict) and json.loads(content[0].text) == obj
        raw = json.dumps(obj, ensure_ascii=False)
        for secret in ("王小明", "13912345678", "hr@example.org", "ou_private", "sk-private",
                       "test.invalid", "client_token", "local-test-token", "jd_text", "job_key", TEXT):
            assert secret not in raw
        return obj

    async def run():
        a = await call("list_jobs", limit=1)
        assert a["has_more"] and a["items"][0]["job_id"] == jid
        b = await call("list_jobs", cursor=a["next_cursor"], limit=1)
        assert b["items"][0]["job_id"] == pending["job_id"] and b["next_cursor"] is None
        page = await call("list_jobs", status="pending_approval", eval_status="SCORED")
        assert len(page["items"]) == 1 and calls[-1][1] == {
            "limit": "10", "status": "pending_approval", "track": "any", "eval_status": "SCORED"}
        filtered = await call("list_jobs", status="pending_approval", min_score=45, track="a", eval_status="SCORED")
        assert filtered["items"] == [] and calls[-1][1] == {
            "limit": "10", "status": "pending_approval", "track": "a", "min_score": "45", "eval_status": "SCORED"}
        brief = await call("get_job_brief", job_id=jid)
        assert calls[-2:] == [(f"/api/v1/jobs/{jid}", {"view": "brief"}),
                              (f"/api/v1/tasks/{job['task_id']}", {"view": "brief"})]
        assert brief["track_a_score"] is brief["track_b_score"] is None
        assert brief["track_a_decision"] == page["items"][0]["track_a_decision"] == "STRONG_APPLY"
        assert brief["dimensions"] == [] and "EV-06(L2)" in brief["evidence_badges"]
        assert "EV-21" not in str(brief)
        assert brief["application_status"] == "已投递" and "周三面试" in brief["hr_feedback"]
        assert brief["pitch_angles"] == [] and "核对交付年限" in brief["card_risk_line"]
        empty = await call("get_job_brief", job_id=pending["job_id"])
        assert empty["eval_status"] is None and empty["dimensions"] == []
        report = await call("analyze_hangzhou_market")
        assert report["totals"]["jobs"] == 2 and report["evidence_hit_frequency"]["EV-06"] == 1
        titles = await call("list_hidden_ai_titles")
        assert titles["hidden_ai_roles"] == report["hidden_ai_roles"]
        assert {"Agent", "产品经理"} <= set(titles["recommended_search_keywords"])
        evidence = await call("get_candidate_evidence", min_level="L2", evidence_id="EV-09")
        assert calls[-1] == ("/api/v1/profile/summary", {"min_level": "L2", "evidence_id": "EV-09"})
        assert len(evidence["evidence_items"]) == 1 and evidence["evidence_items"][0]["forbidden_claims"]
        assert not (await call("get_candidate_evidence", min_level="L3", evidence_id="EV-09"))["evidence_items"]

    asyncio.run(run())
    assert store.path.read_bytes() == before


def test_every_tool_fails_cleanly_when_offline(monkeypatch):
    monkeypatch.setattr(config, "local_token", lambda: "never-print-this")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        monkeypatch.setattr(config, "API_URL", f"http://127.0.0.1:{sock.getsockname()[1]}")
    for name in sorted(TOOLS):
        args = {"job_id": "a" * 32} if name == "get_job_brief" else {}
        with pytest.raises(ToolError, match="无法读取本机 FastAPI") as exc:
            asyncio.run(mcp_server.mcp.call_tool(name, args))
        assert "never-print-this" not in str(exc.value) and "Traceback" not in str(exc.value)


def test_invalid_inputs_and_non_loopback_rejected_before_auth(monkeypatch):
    monkeypatch.setattr(config, "local_token", lambda: pytest.fail("must reject before reading token"))
    for name, args in [
        ("list_jobs", {"owner_id": "other"}), ("list_jobs", {"limit": "10"}), ("list_jobs", {"limit": 51}),
        ("list_jobs", {"min_score": True}), ("list_jobs", {"min_score": -1}), ("list_jobs", {"track": "all"}),
        ("list_jobs", {"cursor": "../bad"}), ("get_job_brief", {"job_id": "../../internal/cards/claim"}),
        ("get_candidate_evidence", {"evidence_id": "EV-01&owner_id=other"}),
        ("get_candidate_evidence", {"min_level": "L6"}), ("analyze_hangzhou_market", {"write": True}),
        ("list_hidden_ai_titles", {"owner_id": "other"}),
    ]:
        with pytest.raises(ToolError, match="参数无效"):
            asyncio.run(mcp_server.mcp.call_tool(name, args))
    monkeypatch.setattr(config, "API_URL", "http://127.0.0.1:8000@external.invalid/")
    with pytest.raises(ToolError, match="仅允许访问本机"):
        asyncio.run(mcp_server.mcp.call_tool("list_jobs", {}))
