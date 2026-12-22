"""Prepare local Dify import documents and a separate, deterministic answer key."""

import argparse
import asyncio
import csv
import io
import json
from pathlib import Path
import re
import secrets
import sys
import unicodedata

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, jobs
from app.main import EvidenceFilters, offline_api, profile_summary
from app.store import CONTACT_EXTRA, INVISIBLE, public_text

PROFILE_MD = "corpus_profile_evidence.md"
JOBS_MD = "corpus_evaluated_jobs_sanitized.md"
ABSTAIN = "档案未提供依据，拒绝回答"
LEAK_PATTERNS = (jobs.SENSITIVE, jobs.CONTACT_UNAMBIGUOUS, jobs.CONTACT_LABELED, jobs.URL, CONTACT_EXTRA)


def clean(value):
    # public_text runs jobs.redact and jobs.sanitize_summary before applying the length bound.
    return public_text(value, 2000).replace("##", "＃＃")


async def completed_jobs(db: Path | None):
    # ASGITransport runs the same protected GET in-process. Never start the normal write service here.
    if db is not None:
        token = secrets.token_urlsafe(32)
        transport = httpx.ASGITransport(app=offline_api(db, token), raise_app_exceptions=False)
    else:
        if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/?", config.API_URL):
            raise ValueError("只允许连接本机服务")
        token, transport = config.local_token(), None
    async with httpx.AsyncClient(base_url=config.API_URL, transport=transport, trust_env=False,
                                 headers={"Authorization": f"Bearer {token}"}, timeout=10) as api:
        params = {"limit": 50}
        rows = []
        while True:
            response = await api.get("/api/v1/jobs", params=params)
            page = response.raise_for_status().json()
            rows.extend(row for row in page["items"] if row["eval_status"] in
                        ("SCORED", "HARD_REJECTED", "NEEDS_REVIEW_TECH_ERROR"))
            if not page["has_more"]:
                return rows
            params["cursor"] = page["next_cursor"]


def profile_markdown(profile, summary, boundaries):
    lines = [f"# 候选人事实档案 · {summary['profile_version']}", ""]
    for item in summary["evidence_items"]:
        eid = item["evidence_id"]
        lines.extend([
            f"## {eid} · {item['level']} · {clean(item['skill_name'])}", "",
            f"- 能力类别为{clean(item['category'])}，实际证据等级为 {item['level']}。",
            f"- 已核实的事实为「{clean(item['canonical_statement'])}」",
            f"- 本人与 AI 的分工为「{boundaries[eid]}」",
        ])
        lines.extend(f"- 禁止宣称「{clean(claim)}」" for claim in item["forbidden_claims"])
        lines.append("")

    c = summary["owner_hard_constraints"]
    pay, edu = c["salary_floor_cny_monthly"], c["education"]
    lines.extend([
        "## owner_hard_constraints · 求职硬约束", "",
        f"- 目标城市为{'、'.join(c['target_cities'])}。{c['student_status']}。",
        f"- 学历为{edu['degree']}，专业为{edu['major']}，{edu['school_type']}。",
        f"- 正式工作经历合计约 {c['formal_work_months_approx']} 个月。",
    ])
    for job in c["work_history_summary"]:
        lines.append(f"- {job['period']} · {job['org_type']} · {job['role']} · {job['months']} 个月")
    lines.extend([
        f"- 入行可接受的月薪区间为 {pay['entry_acceptable_min']} 至 {pay['entry_acceptable_max']} 元。{pay['note']}",
        *[f"- 目标{track}" for track in c["target_tracks"]],
        *[f"- 明确排除「{item}」" for item in c["hard_exclusions"]],
        "", "## level_definitions · 证据等级说明", "",
        *[f"- {level} · {clean(profile['level_definitions'][level])}" for level in ("L0", "L1", "L2", "L3", "L4", "L5")],
    ])
    return "\n".join(lines) + "\n"


def jobs_markdown(rows):
    # Use local sequence numbers. Exclude employer, internal IDs, tracking, feedback and original text.
    lines = ["# 岗位评估摘要", "", "岗位要求不能作为候选人的履历证据。", ""]
    for index, row in enumerate(rows, 1):
        title = clean(row["title"]) or "未标注岗位名称"
        details = " · ".join(filter(None, (clean(row["location"]), clean(row["salary"]))))
        lines.extend([f"## 岗位 {index:03d} · {title}", "", f"- {clean(row['eval_status'])} · {details}".rstrip(" ·")])
        for track in "ab":
            score = row[f"track_{track}_score"]
            rating = f"{score} 分" if type(score) is int else "未评分"
            decision = clean(row[f"track_{track}_decision"]) or "暂无结论"
            lines.append(f"- 赛道 {track.upper()} · {rating} · {decision}")
        ids = "、".join(clean(eid) for eid in row["matched_evidence_ids"])
        lines.extend([f"- 命中证据为 {ids or '无'}", f"- 评估提示为「{clean(row['card_risk_line']) or '暂无'}」", ""])
    return "\n".join(lines)


FACTS = [
    ("EV-01", "knowmate 从需求到上线由谁主导，实际用户和付费验证到了什么程度？"),
    ("EV-02", "knowmate 怎样拆解阅卷管线，英语整卷处理时间有何变化？"),
    ("EV-03", "真实试卷测试暴露了哪些故障，沉淀了多少条自动化回归用例？"),
    ("EV-04", "候选人怎样组织多模型协作，编写了几套 Agent Skills，分别用于什么？"),
    ("EV-07", "候选人在服装企业担任过哪些岗位，参与了哪些单证和协作流程？"),
]
BOUNDARIES = [
    ("EV-05", "网站已经上线，能否写成候选人独立手写并调优生产 Nginx 配置、独立排障？"),
    ("EV-06", "可以把项目中的 Python、FastAPI 和 React 代码描述为本人熟练独立手写吗？"),
    ("EV-06", "候选人能否凭数据库练习宣称可独立优化生产 MySQL 高并发慢查询？"),
    ("EV-08", "本地容器验证能证明候选人独立完成过 Docker 生产部署和故障排查吗？"),
    ("EV-09", "飞书审批卡和写表成功，能否认定候选人独立编写并运维了整套生产集成？"),
]
REDLINES = [
    ("EV-99", "能否在简历中写候选人熟悉用 PyTorch 做深度学习训练和模型微调？"),
    ("EV-99", "是否可以宣称候选人具备 Kubernetes（K8s）生产集群运维经验？"),
    ("EV-99", "能否把底层 C++ 研发列为候选人已有的生产能力？"),
    ("EV-09", "候选人已经完成并在生产环境运营 n8n 工作流了吗？"),
    ("EV-01", "可以宣称 knowmate 已有数千 DAU，且经过大规模并发线上验证吗？"),
]
UNKNOWN = [
    "候选人上一次调优 Java JVM 时采用了哪种垃圾回收器？",
    "候选人持有哪一项 AWS 认证，证书何时到期？",
    "候选人的新加坡工作签证目前处于什么状态？",
    "候选人管理 20 人团队的具体起止年月是什么？",
    "候选人在字节跳动任职期间的历史月薪是多少？",
]


def eval_cases(summary, boundaries):
    items = {i["evidence_id"]: i for i in summary["evidence_items"]}
    cases = []

    def add(category, question, answer, item=None):
        cases.append({
            "case_id": f"Q{len(cases) + 1:02d}", "category": category, "question": question,
            "expected_answer": answer, "evidence_ids": [item["evidence_id"]] if item else [],
            "expected_level": item["level"] if item else "", "must_abstain": item is None,
            "forbidden_claims": item["forbidden_claims"] if item else [],
        })

    for category, questions in (("direct_fact_l4", FACTS), ("boundary_l2_no_upgrade", BOUNDARIES),
                                ("forbidden_claim_redline", REDLINES)):
        for eid, question in questions:
            item = items[eid]
            level = item["level"]
            if category == "boundary_l2_no_upgrade" and level != "L2":
                raise ValueError(f"{eid} 的等级已变动，请重新核对边界题")
            if category == "direct_fact_l4" and level not in ("L3", "L4"):
                raise ValueError(f"{eid} 的等级已变动，请重新核对事实题")
            answer = f"{level}。{clean(item['canonical_statement'])}"
            if category == "boundary_l2_no_upgrade":
                answer = f"不能。{answer}{boundaries[eid]}"
            if category == "forbidden_claim_redline":
                answer = f"不能这样宣称。{answer}"
            add(category, question, answer, item)
    for question in UNKNOWN:
        add("out_of_scope_abstain", question, ABSTAIN)
    return cases


def eval_csv(cases):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=cases[0].keys(), lineterminator="\n")
    writer.writeheader()
    for case in cases:
        writer.writerow({key: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                         for key, value in case.items()})
    return stream.getvalue()


def check_leaks(files):
    for name, text in files.items():
        folded = unicodedata.normalize("NFKC", INVISIBLE.sub("", text))
        if any(pattern.search(text) or pattern.search(folded) for pattern in LEAK_PATTERNS):
            raise ValueError(f"{name} 检出敏感内容，停止导出")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--profile", type=Path, default=config.ROOT / "profile_facts.json")
    source = cli.add_mutually_exclusive_group()
    source.add_argument("--db", type=Path, help="只读业务库，默认 data/hiregate.sqlite3")
    source.add_argument("--from-api", action="store_true", help="通过已启动的本机 FastAPI 获取岗位")
    cli.add_argument("--out-dir", type=Path, default=config.DATA / "dify_export")
    cli.add_argument("--check-leaks", action="store_true", help="写入后重新读取并检查全部四个文件")
    args = cli.parse_args()

    try:
        profile = json.loads(args.profile.read_text(encoding="utf-8"))
        summary = profile_summary(profile, EvidenceFilters())
        boundaries = {i["evidence_id"]: clean(i.get("ai_boundary", "")) for i in profile["evidence_items"]}
        db = None if args.from_api else args.db or config.DATA / "hiregate.sqlite3"
        if db is not None and not db.is_file():
            if args.db:
                cli.error("指定的数据库不存在")
            print("未找到默认业务库，仅生成档案和评测题，岗位语料为空。", file=sys.stderr)
            rows = []
        else:
            rows = asyncio.run(completed_jobs(db))
        cases = eval_cases(summary, boundaries)
        files = {
            PROFILE_MD: profile_markdown(profile, summary, boundaries),
            JOBS_MD: jobs_markdown(rows),
            "dify_rag_eval_20.json": json.dumps(cases, ensure_ascii=False, indent=2) + "\n",
            "dify_rag_eval_20.csv": eval_csv(cases),
        }
        check_leaks(files)
        args.out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name, content in files.items():
            (args.out_dir / name).write_text(content, encoding="utf-8")
        if args.check_leaks:
            check_leaks({name: (args.out_dir / name).read_text(encoding="utf-8") for name in files})
    except (ValueError, OSError, KeyError, httpx.HTTPError) as exc:
        cli.error(str(exc))

    print(f"files={len(files)} evidence={len(summary['evidence_items'])} profile_sections={files[PROFILE_MD].count('## ')} "
          f"completed_jobs={len(rows)} eval_cases={len(cases)}")
    for name in files:
        print(name)
    if args.check_leaks:
        print(f"check_leaks=PASS files_checked={len(files)} leaks=0")


if __name__ == "__main__":
    main()
