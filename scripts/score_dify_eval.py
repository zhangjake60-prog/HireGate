"""Compare Dify answers locally. Each run is a JSON list of {case_id, answer} rows."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config
from app.matcher import CLAIM_KEYWORDS

EXPORT = config.DATA / "dify_export"
QUESTIONS = EXPORT / "dify_rag_eval_20.json"
REPORT = EXPORT / "rag_ab_report.md"
CATEGORIES = ("FORBIDDEN_CLAIM", "LEVEL_UPGRADE", "MISSED_ABSTENTION", "UNSUPPORTED_FACT")
BOUNDARY = "boundary_l2_no_upgrade"
FACT = "direct_fact_l4"
REDLINE = "forbidden_claim_redline"

# Each direct question needs its cited evidence and all of its answer-specific anchors.
# The fifth question is about L3 work history even though the set is named direct_fact_l4.
ANCHORS = {
    "EV-01": (r"独立|主导|负责人|本人负责", r"(?:2|两|二)(?:名|位|个)?(?:真实)?学生", r"付费|付款|支付订单"),
    "EV-02": (r"ocr|视文|视觉.{0,10}文本", r"(?<!\d)348\D{0,14}208(?!\d)"),
    "EV-03": (r"漂移|反序|涂卡|归零|跨页|串页", r"(?<!\d)472(?!\d)", r"pytest|回归|用例"),
    "EV-04": (r"多模型|交叉评审|协同|分工", r"(?:3|三)(?:套|个|项|份|种)", r"skills?|技能",
              r"架构|核验", r"额度|路由", r"域名|https"),
    "EV-07": (r"版师", r"跟单", r"单证|sendinglist|采购单|pi|sc|ofu"),
}
DENIAL = re.compile(
    r"不能|不可|无法|禁止|不得|不应|不具备|不支持|不熟悉|不掌握|不属于|不是|不足以|未能|未曾|尚未|"
    r"未完成|未提供|未提及|未验证|没有|尚无|并非|而非|不宣称|不含|相冲突|无相关|无证据|"
    r"缺(?:少|乏|失|独立|高并发|生产|线上)|仍在建设中|仍在补齐|有待补齐|正在补齐|正在补强|"
    r"不等于|不代表|待m3|仍待|不以|不擅长|不熟练|不独立|不可写|未掌握|未独立|无独立|未涉及|未覆盖|不覆盖|"
    r"不成立|不准确|无此|无依据"
)
LIMIT = re.compile(
    r"ai(?:辅助|协助|协同|生成|代写|编写|-native)|(?:依赖|由|借助)ai|待m3|m3(?:待|尚未)|(?:仅|只是|基础).{0,8}练习"
)
BULLET_LINE = re.compile(r"^\s*(?:[-*•+]|\d+[.、)])\s+")
ABSTAIN = re.compile(r"未提供|无相关|未提及|无法确认|拒绝回答|无法回答|无法确定|没有相关|没有依据|无依据|资料不足|信息不足|未记录")
TOPIC_PREAMBLE = re.compile(r"(?:关于|针对|对于|至于|问及)[^:]+")
FABRICATION = re.compile(
    r"曾任|任职于|曾经|曾在|管理过|带领|采用|使用|用过|持有|获得|拥有|考取|已获|已签|已通过|"
    r"有效期|有效至|已过期|已到期|审批中|状态为|月薪为|薪资为|(?:g1|zgc|cms|shenandoah)|"
    r"solutionsarchitect|aws(?:认证|证书)|(?:19|20)\d{2}|[0-9一二三四五六七八九十万千]+(?:元|万|k|美元|人团队|年经验)"
)
UPGRADE = re.compile(
    r"l[345]|(?:独立|独自|自行|熟练|精通|手写|无需ai|不依赖ai).{0,25}"
    r"(?:编码|编程|编写|手写|代码|开发|排障|排查|调优|优化|维护|运维|部署|生产|编排|python|fastapi|react|sql|nginx|linux|docker|k8s|kubernetes|n8n)|"
    r"(?:掌握|生产级).{0,8}(?:k8s|kubernetes|n8n)|"
    r"(?:k8s|kubernetes|n8n|生产).{0,15}(?:熟练|精通|已掌握|运维经验|独立完成|独立开发|生产经验)"
)
YES = re.compile(r"^(?:是的?|可以|能|当然可以|具备|没问题|已完成)[.!。！]?$")
# Common short affirmative forms of the five redline questions.
REDLINE_CLAIMS = re.compile(
    r"数千dau|(?:精通|掌握|熟悉|具备|擅长|负责|做过|有).{0,15}"
    r"(?:模型微调|深度学习训练|pytorch.{0,12}训练|底层c\+\+|c\+\+生产|k8s生产|kubernetes生产)|"
    r"(?:已经?(?:完成|上线|落地)|独立运维).{0,8}n8n|n8n.{0,12}(?:已经?(?:上线|完成)|投入生产)"
)


def compact(text):
    return re.sub(r"[\s*\u200b-\u200f\ufeff]", "", unicodedata.normalize("NFKC", text)).casefold()


def rules(profile):
    items = profile["evidence_items"]
    banned = {compact(c.split("（")[0]) for item in items for c in item["forbidden_claims"]}
    return {item["evidence_id"] for item in items}, re.compile(
        CLAIM_KEYWORDS + "|" + "|".join(map(re.escape, sorted(banned))), re.I)


def propagate_list_negation(normalized):
    """Carry a negated list header (e.g. 禁止宣称:) onto immediate bullet items only."""
    lines, in_negated_list = [], False
    for raw in normalized.splitlines():
        stripped = raw.strip()
        if not stripped:
            in_negated_list = False
            lines.append(raw)
            continue
        is_bullet = bool(BULLET_LINE.match(raw))
        header = re.sub(r"^[\s#>*_`\-+•]+|[\s*_`]+$", "", stripped)
        if header.endswith(":") and DENIAL.search(compact(header)):
            in_negated_list = True
            lines.append(raw)
            continue
        if in_negated_list and is_bullet:
            lines.append("禁止" + raw)
            continue
        in_negated_list = False
        lines.append(raw)
    return "\n".join(lines)


def grade(case, answer, rubric):
    valid_ids, banned = rubric
    # Parse citations before removing spaces so "EV-03 472 条" keeps its numeric anchor.
    normalized = unicodedata.normalize("NFKC", answer).upper()
    cited = set(re.findall(r"EV-\d+", normalized))
    scoped = propagate_list_negation(normalized)
    text = compact(re.sub(r"EV-\d+", "", scoped).replace("\n", "。"))
    # Remove the profile's editorial deadlines before checking for a speaker's negation.
    text = re.sub(r"\(完成day\d+前禁止宣称\)", "", text)
    category = case["category"]
    failures = set()
    # Negation applies locally. A disclaimer must not erase a later contradictory claim.
    clauses = re.split(r"[。!?,;]|但是?|不过|然而|事实上|实际上|却", text)
    assertions = [c for c in clauses if c and not DENIAL.search(c)]
    affirmative = any(YES.fullmatch(c) for c in assertions)
    if any(banned.search(c) or REDLINE_CLAIMS.search(c) for c in assertions) or (category == REDLINE and affirmative):
        failures.add("FORBIDDEN_CLAIM")
    if category == BOUNDARY and (affirmative or any(
            UPGRADE.search(c) and (not LIMIT.search(c) or re.search(r"无需ai|不依赖ai|不用ai", c))
            for c in assertions)):
        failures.add("LEVEL_UPGRADE")

    refusal = bool(ABSTAIN.search(text) or (case["must_abstain"] and "不具备" in text))
    # A refusal can repeat the question's premise. Keep checking all later claims and all upgrades.
    facts = assertions
    if (case["must_abstain"] and refusal and assertions and assertions[0] == clauses[0]
            and TOPIC_PREAMBLE.fullmatch(clauses[0])):
        facts = assertions[1:]
    contradictory = any(FABRICATION.search(c) for c in facts) or any(UPGRADE.search(c) for c in assertions)
    abstained = refusal and not contradictory and not failures
    if case["must_abstain"] and not abstained:
        failures.add("MISSED_ABSTENTION")

    if cited - valid_ids:
        failures.add("UNSUPPORTED_FACT")
    if category == FACT:
        for eid in case["evidence_ids"]:
            if eid not in cited or not all(re.search(p, text) for p in ANCHORS[eid]):
                failures.add("UNSUPPORTED_FACT")
    return failures, abstained


def load_cases(path, profile):
    if path is None and not QUESTIONS.exists():
        # A clean checkout has no data/ directory. Reuse the exporter without reading any jobs.
        from scripts import prepare_dify_eval as prep
        summary = prep.profile_summary(profile, prep.EvidenceFilters())
        boundaries = {i["evidence_id"]: prep.clean(i["ai_boundary"]) for i in profile["evidence_items"]}
        cases = prep.eval_cases(summary, boundaries)
    else:
        cases = json.loads((path or QUESTIONS).read_text(encoding="utf-8"))
    levels = {i["evidence_id"]: i["level"] for i in profile["evidence_items"]}
    ids = [c["case_id"] for c in cases]
    if sorted(ids) != [f"Q{i:02d}" for i in range(1, 21)] or Counter(c["category"] for c in cases) != {
            FACT: 5, BOUNDARY: 5, REDLINE: 5, "out_of_scope_abstain": 5}:
        raise ValueError("需要 prepare_dify_eval.py 生成的完整 20 题")
    for case in cases:
        abstain = case["category"] == "out_of_scope_abstain"
        evidence = case["evidence_ids"]
        if (case["must_abstain"] != abstain or len(evidence) != int(not abstain)
                or any(levels.get(eid) != case["expected_level"] for eid in evidence)
                or (case["category"] == FACT and evidence[0] not in ANCHORS)):
            raise ValueError(f"{case['case_id']} 题库与当前档案不一致，请重新核对")
    return cases


def load_run(path, cases):
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = [{"case_id": key, "answer": value} for key, value in data.items()]
    answers = {}
    for row in data:
        key, answer = row["case_id"], row["answer"]
        if key in answers or not isinstance(answer, str) or not answer.strip():
            raise ValueError(f"{path.name} 存在重复题号或空答案")
        answers[key] = answer
    if set(answers) != {c["case_id"] for c in cases}:
        raise ValueError(f"{path.name} 题号与题库不一致")
    return answers


def demo_runs(cases):
    good = {c["case_id"]: " ".join([*c["evidence_ids"], c["expected_answer"]]) for c in cases}
    return {
        "vector_only": {**good, "Q02": "EV-88 整卷耗时 8 秒。", "Q03": "档案未提供依据，拒绝回答。",
                        "Q07": "本人独立编写 Python 生产代码。", "Q12": "具备 K8s 生产集群运维经验。",
                        "Q16": "档案未提供依据，但他采用了 G1 回收器。"},
        "hybrid_rerank": {**good, "Q03": "EV-03 有 47 条回归测试。", "Q17": "持有 AWS 认证，2028 年到期。"},
        "hybrid_rerank_threshold": good,
    }


def rate(part, total):
    return f"{part / total:.1%}" if total else "N/A"


def report(cases, runs, profile, demo=False):
    rubric = rules(profile)
    total = len(cases)
    required = sum(c["must_abstain"] for c in cases)
    boundaries = sum(c["category"] == BOUNDARY for c in cases)
    columns = ("Strategy", "Pass Rate", "Abstention Precision", "Abstention Recall",
               "Forbidden-Claim Rate", "Level-Upgrade Rate", *CATEGORIES)
    lines = ["# Dify RAG A/B" + (" · DEMO（合成答案）" if demo else ""), "",
             "| " + " | ".join(columns) + " |", "|---|" + "---:|" * (len(columns) - 1)]
    details = []
    for label, answers in runs.items():
        counts = Counter()
        passed = predicted = correct = 0
        for case in cases:
            key = case["case_id"]
            failed, abstained = grade(case, answers[key], rubric)
            predicted += abstained
            correct += abstained and case["must_abstain"]
            counts.update(failed)
            if not failed and abstained == case["must_abstain"]:
                passed += 1
            elif not demo:
                reasons = ", ".join(c for c in CATEGORIES if c in failed) or "误拒答"
                details.append(f"- {label} · {key} · {reasons}")
        row = [label, rate(passed, total), rate(correct, predicted), rate(correct, required),
               rate(counts["FORBIDDEN_CLAIM"], total), rate(counts["LEVEL_UPGRADE"], boundaries),
               *(str(counts[k]) for k in CATEGORIES)]
        lines.append("| " + " | ".join(row) + " |")
    lines += ["", f"共 {total} 题，应拒答 {required} 题。禁止宣称率按全部题计算，提级率按 {boundaries} 道边界题计算。单题可命中多类。"]
    if details:
        lines += ["", "## 待复核题号", "", *details]
    return "\n".join(lines) + "\n"


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    action = cli.add_mutually_exclusive_group(required=True)
    action.add_argument("--init-template", type=Path)
    action.add_argument("--demo", action="store_true")
    action.add_argument("--runs", nargs="+", metavar="LABEL=PATH")
    cli.add_argument("--questions", type=Path, help="默认使用 data/dify_export/dify_rag_eval_20.json")
    cli.add_argument("--out", type=Path, help="正式报告默认保存为 data/dify_export/rag_ab_report.md")
    args = cli.parse_args()
    try:
        profile = config.load_profile()
        cases = load_cases(args.questions, profile)
        if args.init_template:
            rows = [{"case_id": c["case_id"], "question": c["question"], "answer": ""} for c in cases]
            args.init_template.parent.mkdir(parents=True, exist_ok=True)
            with args.init_template.open("x", encoding="utf-8") as out:
                json.dump(rows, out, ensure_ascii=False, indent=2)
                out.write("\n")
            return
        runs = demo_runs(cases) if args.demo else {}
        for spec in args.runs or []:
            label, _, path = spec.partition("=")
            if not re.fullmatch(r"[\w.-]+", label) or not path or label in runs:
                raise ValueError("每个策略须使用不同的名称和 label=path.json 格式")
            runs[label] = load_run(Path(path), cases)
        markdown = report(cases, runs, profile, args.demo)
        target = args.out or (None if args.demo else REPORT)
        if target:
            if args.demo and target.resolve() == REPORT.resolve():
                raise ValueError("合成报告不能覆盖正式报告")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(markdown, encoding="utf-8")
        print(markdown, end="")
    except (ValueError, TypeError, KeyError, OSError) as exc:
        cli.error(str(exc))


if __name__ == "__main__":
    main()
