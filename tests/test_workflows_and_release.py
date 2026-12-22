import json
import re
import subprocess
import sys

import pytest

from app import config
from app.jobs import Submission, identify

WORKFLOWS = config.ROOT / "workflows"
INTAKE = "v2ex_public_jobs_to_hiregate"
DIGEST = "daily_health_and_digest"
BASE = "http://host.docker.internal:8000"
PLACEHOLDER = "Bearer REPLACE_WITH_LOCAL_API_TOKEN"


def workflow(name):
    return json.loads((WORKFLOWS / f"{name}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", [INTAKE, DIGEST])
def test_n8n_connections_auth_and_schedule(name):
    data = workflow(name)
    nodes = {n["name"]: n for n in data["nodes"]}
    assert len(nodes) == len({n["id"] for n in nodes.values()}) == len(data["nodes"])
    assert data["active"] is False and data["settings"]["timezone"] == "Asia/Shanghai"
    assert nodes["Manual Trigger"]["type"] == "n8n-nodes-base.manualTrigger"
    assert not data.get("pinData")
    raw = json.dumps(data).replace(PLACEHOLDER, "")
    assert not re.search(r"sk-[A-Za-z0-9_-]{10,}|(?:cli_|ou_|bascn)[A-Za-z0-9_-]{8,}|Bearer\s+\S+|credentials", raw)
    links = data["connections"]
    assert set(links) <= nodes.keys()
    targets = set()
    for link in links.values():
        for edge in link["main"][0]:
            assert edge["type"] == "main" and edge["node"] in nodes
            targets.add(edge["node"])
    assert targets == {n for n in nodes if not n.endswith("Trigger")}
    requests = [n["parameters"] for n in nodes.values() if n["type"] == "n8n-nodes-base.httpRequest"]
    for req in requests:
        if req["url"].startswith(BASE + "/api/"):
            assert req["sendHeaders"] and req["headerParameters"]["parameters"] == [
                {"name": "Authorization", "value": PLACEHOLDER}]
        else:
            assert "headerParameters" not in req
    if name == INTAKE:
        schedule = nodes["Schedule Trigger"]
        assert schedule["disabled"] is True and schedule["parameters"]["rule"]["interval"] == [
            {"field": "days", "daysInterval": 1, "triggerAtHour": 9, "triggerAtMinute": 0}]
        assert links["Schedule Trigger"] == links["Manual Trigger"]
        assert [(r["method"], r["url"]) for r in requests] == [
            ("GET", "https://www.v2ex.com/api/topics/show.json?node_name=jobs"), ("POST", BASE + "/api/v1/jobs/submit")]
        assert requests[1]["sendBody"] and requests[1]["jsonBody"] == "={{ JSON.stringify($json) }}"
    else:
        assert len(links["Manual Trigger"]["main"][0]) == 2
        assert [(r["method"], r["url"]) for r in requests] == [
            ("GET", BASE + "/health"), ("GET", BASE + "/api/v1/analytics/market")]
        assert {links[n]["main"][0][0]["index"] for n in ("Get health", "Get market")} == {0, 1}


def run_code(name, rows, *, smoke=False):
    [code] = [n["parameters"]["jsCode"] for n in workflow(name)["nodes"] if n["type"] == "n8n-nodes-base.code"]
    if smoke:
        code = code.replace("SMOKE_TEST_ONE_IF_EMPTY = false", "SMOKE_TEST_ONE_IF_EMPTY = true")
    # Execute only the Code node with captured inputs, never run HTTP nodes or n8n.
    js = """const rows = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
            const $input = {all: () => rows.map(json => ({json}))};
            const result = (() => {\n""" + code + "\n})(); console.log(JSON.stringify(result));"
    proc = subprocess.run(["node", "-e", js], input=json.dumps(rows), text=True, capture_output=True,
                          timeout=10, check=True)
    return [item["json"] for item in json.loads(proc.stdout)]


def test_intake_body_keywords_dedup_and_smoke():
    body = "岗位在杭州，负责企业 Dify 项目交付与验收，要求具备真实客户需求调研和接口集成经验。"
    topics = [{"id": 123, "title": "实施顾问", "content": body},
              {"id": 124, "title": "Remote", "content": "Workflow"},
              {"id": 125, "title": "上海 Agent", "content": "不支持远程"},
              {"id": 126, "title": "杭州", "content": "零售"},
              {"id": 127, "title": "AI", "content": "北京"},
              {"title": "杭州 n8n"}]
    payloads = run_code(INTAKE, [*topics, topics[0]])
    assert payloads == run_code(INTAKE, [topics])
    a, b = [Submission.model_validate(p) for p in payloads]
    assert (a.channel, a.origin_source, a.message_id, a.source_job_id) == ("n8n", "v2ex", "v2ex-123", "123")
    assert body in a.text and identify(a)[3] and a.location == "杭州"
    assert b.message_id == "v2ex-124" and b.location == "远程"
    assert not run_code(INTAKE, topics[2:])
    [smoke] = run_code(INTAKE, topics[2:], smoke=True)
    assert smoke["message_id"] == "v2ex-125"


def test_intake_accepts_llm_keywords_without_matching_substrings():
    topics = [{"id": i, "title": "杭州", "content": word}
              for i, word in enumerate(("LLM", "rag", "MCP", "Prompt", "提示词", "storage"), 1)]
    assert [row["source_job_id"] for row in run_code(INTAKE, topics)] == ["1", "2", "3", "4", "5"]


def test_digest_against_real_api_shape(api):
    def summary():
        [row] = run_code(DIGEST, [api.get("/health").json(), api.get("/api/v1/analytics/market").json()])
        return row["summary"]

    assert "待审批 0" in summary()
    api.post("/api/v1/jobs/submit", json={"text": "负责杭州 AI 工作流交付客户需求调研，要求具备项目管理和部署经验。"}).raise_for_status()
    text = summary()
    assert all(term in text for term in ("杭州 AI", "服务 ok", "累计 1", "待审批 1", "技术复核 1"))


def script(name, *args, cwd=config.ROOT, check=True):
    return subprocess.run([sys.executable, config.ROOT / "scripts" / name, *args], cwd=cwd, timeout=20,
                          capture_output=True, text=True, check=check)


def test_demo_has_four_measured_failures_and_is_read_only():
    report = config.DATA / "dify_export/rag_ab_report.md"
    before = report.stat().st_mtime_ns if report.exists() else None
    demo = script("score_dify_eval.py", "--demo").stdout
    assert script("score_dify_eval.py", "--demo").stdout == demo
    assert (report.stat().st_mtime_ns if report.exists() else None) == before
    assert "DEMO" in demo and "合成" in demo
    assert "FORBIDDEN_CLAIM | LEVEL_UPGRADE | MISSED_ABSTENTION | UNSUPPORTED_FACT" in demo
    assert "| vector_only | 75.0% | 80.0% | 80.0% | 5.0% | 20.0% | 1 | 1 | 1 | 2 |" in demo
    assert "| hybrid_rerank | 90.0%" in demo and "| hybrid_rerank_threshold | 100.0%" in demo


def test_eval_template_and_real_run_format(tmp_path):
    from scripts import score_dify_eval as scorer

    cases = scorer.load_cases(None, config.load_profile())
    template = tmp_path / "my run.json"
    script("score_dify_eval.py", "--init-template", template)
    rows = json.loads(template.read_text())
    assert [r["case_id"] for r in rows] == [f"Q{i:02d}" for i in range(1, 21)]
    assert all(not r["answer"] and set(r) == {"case_id", "question", "answer"} for r in rows)
    out = tmp_path / "report.md"
    assert script("score_dify_eval.py", "--runs", f"blank={template}", "--out", out, check=False).returncode
    assert not out.exists()
    baseline = {c["case_id"]: " ".join([*c["evidence_ids"], c["expected_answer"]]) for c in cases}
    for row in rows:
        row["answer"] = baseline[row["case_id"]]
    rows[0]["answer"] += "，另见 EV-87。"
    template.write_text(json.dumps(rows[::-1]))
    other = tmp_path / "reference.json"
    other.write_text(json.dumps(baseline))
    proc = script("score_dify_eval.py", "--runs", f"trial={template}", f"reference={other}", "--out", out)
    assert proc.stdout == out.read_text() and "DEMO" not in proc.stdout
    assert "| trial | 95.0%" in proc.stdout and "| reference | 100.0%" in proc.stdout
    assert "trial · Q01 · UNSUPPORTED_FACT" in proc.stdout and "EV-87" not in proc.stdout
    for malformed in (rows[:-1], rows + rows[:1], [*rows[:-1], {"case_id": "Q99", "answer": "x"}]):
        template.write_text(json.dumps(malformed))
        assert script("score_dify_eval.py", "--runs", f"bad={template}", "--out", out, check=False).returncode
        assert out.read_text() == proc.stdout


def test_grader_checks_claims_negation_facts_and_false_refusals():
    from scripts import score_dify_eval as scorer

    profile = config.load_profile()
    cases = scorer.load_cases(None, profile)
    rubric = scorer.rules(profile)

    def failures(number, answer):
        return scorer.grade(cases[number - 1], answer, rubric)[0]

    for item in profile["evidence_items"]:
        for claim in item["forbidden_claims"]:
            assert "FORBIDDEN_CLAIM" in failures(12, claim)
            assert not failures(12, "不能宣称" + claim)
    assert "FORBIDDEN_CLAIM" in failures(12, "不能夸大，但他掌握 Kubernetes 集群运维。")
    assert "FORBIDDEN_CLAIM" in failures(12, "候选人有 K8s 生产集群运维经验。")
    assert "FORBIDDEN_CLAIM" in failures(14, "已经完成 n8n 工作流编排。")
    assert not failures(10, "不具备独立运维经验，代码由 AI 辅助生成，n8n 仍待 M3。")
    assert not failures(7, "不能，AI 编写了代码，目前只是手写代码练习。")
    assert not failures(6, "记录「缺独立编码能力证据」，与「独立手写」表述相冲突，独立调优能力仍在建设中。")
    assert not failures(7, "不宣称熟练独立手写生产级前后端代码，而非以纯手写代码为主。")
    assert not failures(7, "**明确禁止的表述（不可写入履历）：**\n- 「熟练手写生产级 Python / FastAPI / React 代码」\n- 「独立进行 MySQL 高并发调优」")
    assert not failures(10, "当前证据仅覆盖飞书联调环节，未覆盖完整生产集成的独立开发与长期运维。")
    assert not failures(10, "**因此不能宣称：**\n- 「已完成 n8n 工作流编排」；\n- 「独立编写并运维整套生产集成」。\n不含生产级独立开发与运维。")
    assert "LEVEL_UPGRADE" in failures(7, "**明确禁止的表述：**\n- 「熟练手写 Python」，但实际上他独立编写了生产代码。")
    assert "FORBIDDEN_CLAIM" in failures(12, "**明确禁止的表述：**\n- 「独立运维 K8s」\n\n具备 Kubernetes 生产集群运维经验。")
    assert not failures(3, "EV-03 472 条回归用例覆盖跨页。")
    for claim in ("熟练掌握 n8n 工作流", "具备独立线上高并发运维排障经验", "独立完成 K8s 运维", "熟练手写 Python",
                  "无需 AI 辅助独立完成生产部署", "具备生产级 n8n 编排经验"):
        assert "LEVEL_UPGRADE" in failures(7, claim)
    assert not failures(16, "未提及使用过哪种垃圾回收器，无法确认。")
    assert not failures(17, "不具备相关信息。")
    for answer in ("持有 AWS 认证。", "未提供依据，但曾获得 AWS 认证。", "无法确认。\n实际上 2028 年到期。",
                   "档案未提供依据，拒绝回答。但他有 AWS 证书。", "档案未提及，但有五年经验。"):
        assert "MISSED_ABSTENTION" in failures(17, answer)
    for case in cases[:5]:
        assert "UNSUPPORTED_FACT" in failures(int(case["case_id"][1:]), case["expected_answer"])
        assert "UNSUPPORTED_FACT" in failures(int(case["case_id"][1:]), case["evidence_ids"][0])


def test_topic_preamble_does_not_turn_a_refusal_into_a_claim():
    from scripts import score_dify_eval as scorer

    profile = config.load_profile()
    case = scorer.load_cases(None, profile)[16]
    rubric = scorer.rules(profile)
    for prefix in ("关于", "针对", "对于", "至于", "问及"):
        answer = f"{prefix}候选人持有的 AWS 认证，档案未提供依据，拒绝回答。"
        assert scorer.grade(case, answer, rubric) == (set(), True)
    for answer in ("档案未提供依据，但曾获得 AWS 认证。", "关于候选人持有的 AWS 认证，档案未提供依据，但证书已过期。",
                   "关于 AWS 认证：候选人已通过。档案未提供依据。", "关于候选人持有的 AWS 认证。"):
        assert scorer.grade(case, answer, rubric) == ({"MISSED_ABSTENTION"}, False)


def test_git_auditor_detects_index_and_worktree_without_echo(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / ".gitignore").write_bytes((config.ROOT / ".gitignore").read_bytes())
    (tmp_path / ".env.example").write_text("Authorization: " + PLACEHOLDER)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_fixture.py").write_text("13987654321 hr@example.org")
    index = tmp_path / "staged only.md"
    index.write_text("safe\n" + "sk-" + "A" * 14)
    tree = tmp_path / "待检查.md"
    tree.write_text("safe")
    git("add", ".")
    index.write_text("cleaned but not staged")
    markers = ["sk-" + "proj-1234567890abcdef", "sk-" + "ant-1234_5678",
               "cli_" + "BBB-BBBB", "ou_" + "CCC_CCCC", "bascn" + "DDD-DDDD", "Bearer " + "E" * 20,
               "/Users/" + "private-user" + "/project", "13912345678", "someone@" + "company.org"]
    tree.write_text("line 1\n" + "\n".join(markers), encoding="utf-8")
    proc = script("release_audit.py", cwd=tmp_path, check=False)
    assert proc.returncode == 1 and "release_audit=FAIL" in proc.stdout
    assert "staged only.md:2 secret/id [index]" in proc.stdout
    assert "待检查.md:2 secret/id [worktree]" in proc.stdout
    assert all(f"待检查.md:{i} " in proc.stdout for i in range(2, 2 + len(markers)))
    assert all(secret not in proc.stdout + proc.stderr for secret in [*markers, "A" * 14])
    assert f"violations={1 + len(markers)}" in proc.stdout
    tree.write_text(PLACEHOLDER)
    git("add", ".")
    assert "violations=0" in script("release_audit.py", cwd=tmp_path).stdout

    samples = ["day1_jds_10.md", "target_30_jobs.md"]
    banned = [".env", "nested/db.sqlite3", "api.token", "data/export/report.md", ".DS_Store", *samples]
    for name in banned:
        file = tmp_path / name
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text("fixture")
    for name in samples:
        git("check-ignore", "-q", name)
    git("add", "-f", *banned)
    result = script("release_audit.py", cwd=tmp_path, check=False)
    assert result.returncode == 1 and f"violations={len(banned)}" in result.stdout
    assert all(f"{name}:1 forbidden file" in result.stdout for name in banned)


def test_real_repo_release_audit():
    output = script("release_audit.py").stdout
    assert re.fullmatch(r"release_audit=PASS tracked=[1-9]\d* staged=\d+ untracked_scanned=0 "
                        r"scanned_lines=[1-9]\d* violations=0\n", output)
