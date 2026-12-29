"""Run the Day 1 calibration. Only the authenticated FastAPI service may spend budget."""

import argparse
import json
from pathlib import Path
import re
import sys

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, matcher
from app.jobs import Submission, identify
from app.parse_jds import parse_jds

LABELS = {"值得跟进": 2, "必须看": 2, "待核实": 1, "不考虑": 0, "略过": 0}
DECISIONS = {"STRONG_APPLY": 2, "APPLY": 2, "REVIEW": 1, "SKIP": 0}


def mock_extraction(text: str, profile: dict) -> str:
    """Synthetic eval.v2 responses only. No JD IDs, blind labels or final scores."""
    valid_ids = {item["evidence_id"] for item in profile["evidence_items"]}
    workflow = bool(re.search(r"工作流|Agent|智能体", text, re.I))
    delivery = bool(re.search(r"验收|迭代|测试|评测|实验", text))
    domain = bool(re.search(r"服装|供应链|商品", text))
    coding = bool(re.search(r"开发语言|编码|后端开发|编程能力", text))
    experience = bool(re.search(r"\d+\s*年(?:及?以上)?[^。\n]{0,40}经验", text))

    evidence_ids: list[str] = []
    if workflow:
        evidence_ids.append("EV-02")
    if delivery:
        evidence_ids.append("EV-03")
    if domain:
        evidence_ids.append("EV-07")
    if not evidence_ids:
        evidence_ids.append("EV-01")
    evidence_ids.append("EV-06")
    evidence_ids = [eid for eid in dict.fromkeys(evidence_ids) if eid in valid_ids]

    if coding or experience:
        decision = "REVIEW"
    elif workflow and delivery:
        decision = "STRONG_APPLY"
    elif workflow or delivery:
        decision = "APPLY"
    else:
        decision = "REVIEW"

    if workflow and delivery:
        work_summary = "搭建企业 AI 工作流并推进上线验收"
    elif workflow:
        work_summary = "设计并搭建企业 AI 工作流应用"
    elif delivery:
        work_summary = "负责 AI 应用交付测试与持续迭代"
    else:
        work_summary = "协助推进企业 AI 应用方案落地"

    if coding:
        watch_note = "岗位强调独立编程开发，需核实编码比重"
    elif experience:
        watch_note = "岗位注明工作年限要求，需核实是否硬性"
    else:
        watch_note = ""

    return json.dumps(
        {
            "schema_version": "eval.v2",
            "decision": decision,
            "work_summary": work_summary,
            "watch_note": watch_note,
            "evidence_ids": evidence_ids,
            "hard_gap": False,
        },
        ensure_ascii=False,
    )


def live_result(job: Submission, pre: dict) -> tuple[dict, int]:
    calls = 0
    try:
        with httpx.Client(base_url=config.API_URL, trust_env=False, timeout=httpx.Timeout(180, connect=2),
                          headers={"Authorization": "Bearer " + config.local_token()}) as api:
            submitted = api.post("/api/v1/jobs/submit", json=job.model_dump()).raise_for_status().json()
            calls = submitted.get("llm_calls", 0)
            task = api.get("/api/v1/tasks/" + submitted["task_id"]).raise_for_status().json()
            if (task["status"] == "completed" and task["eval_config_version"] in ("eval.v1", "eval.v2")
                    and task["jd_hash"] == identify(job)[2]):
                return task["result"], calls
            return matcher.unscored(pre, "评估尚未完成或服务版本不匹配"), calls
    except (OSError, ValueError, LookupError, TypeError, httpx.HTTPError):
        return matcher.unscored(pre, "请检查本机 FastAPI 和访问令牌"), calls


def compare(label: str, result: dict) -> str:
    if label not in LABELS or result["eval_status"] == matcher.TECH_ERROR:
        return "—"
    rank = max(DECISIONS[result[f"track_{t}_decision"]] for t in "ab")
    if rank == LABELS[label]:
        return "AGREEMENT"
    return "FALSE_POSITIVE" if rank > LABELS[label] else "FALSE_NEGATIVE"


def report(records: list[dict], mode: str) -> str:
    profile = config.load_profile()
    lines = [f"# HireGate 校准 · eval.v2 · {mode} · {profile['profile_version']}", "",
             "| ID | 公司 / 岗位 | 预筛 | 赛道 A | 赛道 B | 命中证据 | 盲标 | 对照 |",
             "|---|---|---|---|---|---|---|---|"]
    rejected = calls = pending = errors = agreements = labeled = 0
    reasons = set()
    for index, row in enumerate(records, 1):
        f = row["fields"]
        blind = row["blind_labels"]
        label = blind.get("我的盲标结论") or blind.get("人工盲标") or "UNLABELED"
        header = re.search(r"(?im)^#+\s*JD[-\s]*(\d+)", row["raw_before"])
        jid = f"JD-{int(header[1]) if header else index:02d}"
        name = " / ".join(filter(None, [f.get("公司名称"), f.get("岗位名称")])) or "—"
        job = Submission(company=f.get("公司名称", ""), title=f.get("岗位名称", ""),
                         salary=f.get("薪资范围", ""), location=f.get("工作城市") or f.get("城市", ""),
                         text=row["jd_text"], url=f.get("原始链接") or None,
                         origin_source=f.get("原招聘来源") or "unknown", source_job_id=f.get("来源岗位ID") or None)
        if not matcher.clean(job.text) or not identify(job)[3]:
            pending += 1
            values = [jid, name, "PENDING_CONTENT", "—", "—", "—", label, "—"]
        else:
            pre = matcher.run_pre_filter(job.text, title=job.title, location=job.location, salary=job.salary)
            if pre["eval_status"] == matcher.HARD_REJECTED:
                rejected += 1
                result = matcher.unscored(pre)
            elif mode == "mock":
                calls += 1
                result = matcher.score_extraction(mock_extraction(job.text, profile), job.text, pre, profile)
            else:
                result, count = live_result(job, pre)
                calls += count
            if result["eval_status"] == matcher.TECH_ERROR:
                errors += 1
                reasons.add(result["tech_error_reason"])
            tag = compare(label, result)
            labeled += tag != "—"
            agreements += tag == "AGREEMENT"
            tracks = []
            for track in "ab":
                decision = result[f"track_{track}_decision"]
                score = result[f"track_{track}_score"]
                tracks.append(f"{decision}({score})" if score is not None else decision)
            values = [jid, name, pre["eval_status"], *tracks, ", ".join(result["matched_evidence_ids"]) or "—",
                      label, tag]
        lines.append("| " + " | ".join(v.replace("|", r"\|") for v in values) + " |")

    accuracy = f"{agreements}/{labeled} ({agreements / labeled:.1%})" if labeled else "N/A（无可对照盲标）"
    note = "（模拟，外部调用 0）" if mode == "mock" else ""
    lines += ["", f"预筛拒绝 {rejected} · LLM 调用 {calls}{note} · pending_content {pending} · 技术错误 {errors} · 准确率 {accuracy}",
              "", "取两赛道较高的意向等级，按值得跟进、待核实、不考虑三档对照。未标注、待补正文和技术错误不计入准确率。"]
    if reasons:
        lines += ["", "技术复核原因包括" + "、".join(sorted(reasons)) + "。"]
    return "\n".join(lines) + "\n"


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--mode", choices=["mock", "live"], default="mock")
    args = cli.parse_args()
    output = report(parse_jds(config.ROOT / "day1_jds_10.md"), args.mode)
    config.DATA.mkdir(mode=0o700, exist_ok=True)
    (config.DATA / "calibration_report_v1.md").write_text(output, encoding="utf-8")
    print(output, end="")


if __name__ == "__main__":
    main()
