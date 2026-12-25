import json

import pytest

from app import config, matcher
from app.parse_jds import parse_jds

PROFILE = config.load_profile()


@pytest.fixture(scope="module")
def local_jds():
    path = config.ROOT / "day1_jds_10.md"
    if not path.is_file():
        pytest.skip("Requires local Day 1 samples")
    return parse_jds(path)


def response(scores=(95,) * 5):
    return {
        "schema_version": "eval.v1",
        "dimensions": [
            {"dim_key": key, "jd_priority": "MUST", "evidence_status": "MATCHED", "dim_score": score,
             "evidence_ids": ["EV-01"], "matched_max_level": "L4", "short_reason": "有交付记录", "gap_or_risk": ""}
            for key, score in zip(matcher.DIM_KEYS, scores, strict=True)
        ],
        "overall": {"card_risk_line": "核对岗位职责", "pitch_angles": []},
    }


def score(data, text=""):
    return matcher.score_extraction(json.dumps(data), text, matcher.run_pre_filter(text), PROFILE)


def test_real_pre_filter(local_jds):
    assert len(local_jds) == 10
    for index, row in enumerate(local_jds[:9], 1):
        f = row["fields"]
        result = matcher.run_pre_filter(row["jd_text"], title=f["岗位名称"], salary=f["薪资范围"])
        assert result["eval_status"] == ("HARD_REJECTED" if index in (8, 9) else "PASS"), index
        assert matcher.run_pre_filter(row["jd_text"])["eval_status"] == result["eval_status"]
        assert result["score"] is None
        assert "MISSING_CITY" in result["suspicious_flags"]


@pytest.mark.parametrize("body", [
    "工作地点：上海市静安区，不支持远程办公", "工作地点：上海，不能远程办公",
    "仅限在校生", "实习不少于4个月", "无薪实习", "实习：无薪",
    "月薪8-11K·13薪", "工资：8000-11500元/月", "月薪1.1万", "负责大模型预训练和 RLHF 算法",
    "主导基于 PyTorch 的分布式模型训练", "负责底层 C++ 引擎开发", "负责电话销售，开拓客户并达成业绩",
    "负责渠道招商、电话邀约、跟进签约",
])
def test_unambiguous_conflicts(body):
    assert matcher.run_pre_filter(body)["eval_status"] == "HARD_REJECTED"


@pytest.mark.parametrize("body", [
    "工作地点：上海，可远程办公", "岗位在杭州，定期出差上海", "年薪10万，月薪面议", "月薪8-12K",
    "薪资11K起", "产品上线后处理8K上下文", "负责企业工作流，熟悉 Python/Java/C++ 至少一门",
    "了解 TensorFlow、PyTorch 训练过程", "岗位职责：AI 应用开发\n加分项：\n有 PyTorch 训练经验",
    "任选一个方向：\n负责模型预训练、RLHF\n负责业务应用开发", "不要求底层 C++ 研发经验",
    "负责电话销售场景的 AI 解决方案设计", "负责AI产品交付，支持渠道销售团队", "在校生优先",
    "工作地点：上海/杭州任选", "可选方向：\n负责模型预训练", "具备模型预训练方面的业务调研经验",
    "底层C++开发\n负责AI产品设计", "负责渠道销售报表数据分析", "负责对接支持8-10K上下文的模型",
])
def test_no_title_or_optional_rejection(body):
    assert matcher.run_pre_filter(body, title="底层C++大模型强化学习电销实习生")["eval_status"] == "PASS"


def test_structured_fields():
    assert matcher.run_pre_filter("负责应用设计", location="深圳")["eval_status"] == "HARD_REJECTED"
    assert matcher.run_pre_filter("负责应用设计", location="上海 远程")["eval_status"] == "PASS"
    assert matcher.run_pre_filter("任选一个方向：\n训练或应用\n任职要求\n必须负责模型预训练")["eval_status"] == "HARD_REJECTED"
    assert matcher.run_pre_filter("负责应用设计", location="杭州")["suspicious_flags"] == []
    assert matcher.run_pre_filter("负责应用设计", salary="300–500元/天", title="实习生")["eval_status"] == "HARD_REJECTED"
    assert matcher.run_pre_filter("负责应用设计", salary="300–500元/天")["eval_status"] == "PASS"
    assert matcher.run_pre_filter("负责应用设计", salary="9k-11k")["eval_status"] == "HARD_REJECTED"


def test_audit_and_weights_by_key():
    data = response((85, 80, 90, 30, 70))
    data["dimensions"][3].update(evidence_ids=["EV-06", "EV-forged", "EV-06"],
                                 short_reason="熟练手写生产级 Python/FastAPI/React 代码")
    data["dimensions"].reverse()
    data["overall"]["pitch_angles"] = ["具备生产级 n8n 工作流编排或运维经验"]
    result = score(data)
    audit = result["guardrail_audit"]
    assert audit["invalid_evidence_ids"] == ["EV-forged"] and len(audit["forbidden_claim_hits"]) >= 2
    d = result["dimensions"][1]
    assert d["evidence_ids"] == ["EV-06"] and d["matched_max_level"] == "L2"
    assert "熟练手写" not in d["short_reason"] and "生产级" not in str(result["overall"])
    assert result["matched_evidence_ids"] == ["EV-01", "EV-06"]
    assert (result["track_a_score"], result["track_b_score"]) == (78, 69)
    assert (result["track_a_decision"], result["track_b_decision"]) == ("STRONG_APPLY", "APPLY")


def test_badges_rank_by_actual_level_then_id_and_keep_l1_in_dimensions():
    data = response()
    data["dimensions"][0].update(evidence_ids=["EV-21"])
    data["dimensions"][1].update(evidence_status="PARTIAL_TRANSFERABLE",
                                 evidence_ids=["EV-06", "EV-07", "EV-02", "EV-05", "EV-10", "EV-12", "EV-20"])
    extra = {"evidence_id": "EV-20", "level": "L5", "forbidden_claims": []}
    extra_l1 = {"evidence_id": "EV-21", "level": "L1", "forbidden_claims": []}
    profile = {**PROFILE, "evidence_items": [*PROFILE["evidence_items"], extra, extra_l1]}
    result = matcher.score_extraction(json.dumps(data), "", matcher.run_pre_filter(""), profile)
    concept = result["dimensions"][0]
    assert concept["evidence_ids"] == ["EV-21"] and concept["matched_max_level"] == "L1"
    assert result["matched_evidence_ids"] == ["EV-20", "EV-01", "EV-02", "EV-07", "EV-05", "EV-06", "EV-10"]
    assert set(result["evidence_levels"]) == set(result["matched_evidence_ids"])


def test_must_missing_and_hard_gap():
    data = response()
    d = data["dimensions"][0]
    d["evidence_ids"] = ["EV-FORGE"]
    result = score(data)
    assert result["dimensions"][0]["matched_max_level"] is None
    assert result["dimensions"][0]["evidence_status"] == "EVIDENCE_MISSING"
    assert result["track_a_score"] == 72 and result["track_b_score"] == 95
    assert result["track_a_decision"] == result["track_b_decision"] == "REVIEW"
    d.update(evidence_ids=["EV-99"], evidence_status="HARD_GAP")
    result = score(data)
    assert result["track_a_score"] == result["track_b_score"] == 44
    assert result["track_a_decision"] == result["track_b_decision"] == "SKIP"
    d["jd_priority"] = "PREFERRED"
    assert score(data)["track_b_decision"] == "STRONG_APPLY"


def test_real_deterministic_caps(local_jds):
    for index, track, expected in [
        (1, "a", 60),
        (3, "a", 44), (3, "b", 44),
        (4, "a", 55), (4, "b", 55),
        (6, "a", 55), (6, "b", 55),
    ]:
        result = score(response(), local_jds[index - 1]["jd_text"])
        assert result[f"track_{track}_score"] == expected
        assert result[f"track_{track}_decision"] == ("SKIP" if expected == 44 else "REVIEW")
        assert result[f"track_{track}_decision"] not in ("APPLY", "STRONG_APPLY")


def test_deterministic_caps_even_if_the_model_is_optimistic():
    optional = "任职要求：负责产品设计。加分项：\n3年以上ERP实施经验\n独立手写算法，慢 SQL 调优。"
    result = score(response(), optional)
    assert result["track_a_score"] == result["track_b_score"] == 95
    assert score(response(), "必须有三年以上 ToB 现场交付经验。")["track_a_score"] == 60
    assert score(response(), "要求有3年及以上ERP系统实施经验。")["track_a_score"] == 60
    k8s = score(response(), "要求独立运维 Kubernetes 生产集群。")
    assert k8s["track_a_score"] == k8s["track_b_score"] == 44
    assert score(response(), "加分项：独立运维 Kubernetes 生产集群。")["track_b_score"] == 95


def test_thresholds():
    for value, decision in [(0, "SKIP"), (44, "SKIP"), (45, "REVIEW"), (61, "REVIEW"),
                            (62, "APPLY"), (77, "APPLY"), (78, "STRONG_APPLY"), (100, "STRONG_APPLY")]:
        result = score(response((value,) * 5))
        assert result["track_a_decision"] == result["track_b_decision"] == decision


def test_strict_schema_rejects_extra_scores_duplicates_wrong_types_and_unknowns():
    for update in [{"dim_key": matcher.DIM_KEYS[1]}, {"dim_key": "total"}, {"dim_score": "90"},
                   {"dim_score": True}, {"dim_score": 101}, {"jd_priority": "OPTIONAL"}, {"score": 100}]:
        data = response()
        data["dimensions"][0].update(update)
        assert score(data)["eval_status"] == matcher.TECH_ERROR
    for update in [{"dimensions": []}, {"primary_score": 100}, {"schema_version": "eval.v2"}]:
        assert score({**response(), **update})["primary_score"] is None


def test_markdown_fenced_json_parses_as_scored():
    payload = json.dumps(response(), ensure_ascii=False)
    for wrapped in (f"```json\n{payload}\n```", f"  ```JSON\r\n{payload}\r\n```  ", f"```\n{payload}\n```"):
        result = matcher.score_extraction(wrapped, "", matcher.run_pre_filter(""), PROFILE)
        assert result["eval_status"] == "SCORED"
        assert result["track_a_score"] == result["track_b_score"] == 95


def test_config_default_timeout_and_dotenv_call_limit(tmp_path, monkeypatch):
    assert config.LLMConfig().timeout_seconds == 60
    (tmp_path / ".env").write_text("LLM_BUDGET_CALLS=12\n", encoding="utf-8")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("LLM_BUDGET_CALLS", "placeholder")
    monkeypatch.delenv("LLM_BUDGET_CALLS")
    assert config.llm_call_limit() == 12


def test_overall_job_summary_fit_summary_schema_and_audit():
    schema = matcher.Extraction.model_json_schema()
    overall_props = schema["$defs"]["Overall"]["properties"]
    assert "job_summary" in overall_props and "fit_summary" in overall_props
    unscored_overall = matcher.unscored(matcher.run_pre_filter(""), "测试错误")["overall"]
    assert unscored_overall["job_summary"] == "" and unscored_overall["fit_summary"] == ""

    # Legacy overall omitting job_summary/fit_summary still validates with empty defaults
    legacy = score(response())
    assert legacy["eval_status"] == "SCORED"
    assert legacy["overall"]["job_summary"] == "" and legacy["overall"]["fit_summary"] == ""

    # List job_summary: caps to <=3 items & <=120 chars total, audits forbidden claims
    data = response()
    data["overall"] = {
        "job_summary": [
            "负责企业级多智能体工作流编排设计与工具调用链路稳定性建设" * 2,
            "熟练手写生产级 Python 代码并推进项目交付验收",
            "维护接口文档与业务团队协同验收上线",
            "第四条超出数量限制",
        ],
        "fit_summary": "工作流与交付验收经验高度匹配" * 5,  # >80 chars, <=200 soft limit
        "card_risk_line": "需核实岗位实际驻场频率与线上高并发架构职责边界" * 3,  # >100 chars, <=160 limit
        "pitch_angles": [],
    }
    audited = score(data)
    assert audited["eval_status"] == "SCORED"
    js = audited["overall"]["job_summary"]
    assert isinstance(js, list) and 1 <= len(js) <= 3
    assert len("\n".join(js)) <= 120
    assert "熟练手写" not in "\n".join(js)
    assert "该表述超出证据范围，需人工核实" in js
    assert audited["guardrail_audit"]["forbidden_claim_hits"]
    assert len(audited["overall"]["fit_summary"]) <= 80
    assert len(audited["overall"]["card_risk_line"]) <= 100

    # Empty list job_summary normalizes to ""
    empty_list = response()
    empty_list["overall"]["job_summary"] = ["", "   "]
    assert score(empty_list)["overall"]["job_summary"] == ""

    # Multi-line string job_summary: bounds to <=3 lines & <=120 chars and catches cross-line forbidden claims
    multiline = response()
    multiline["overall"]["job_summary"] = "负责搭建工作流\n负责客户交付验收\n负责接口测试\n多余第四行"
    multi_out = score(multiline)["overall"]["job_summary"]
    assert isinstance(multi_out, str) and len(multi_out.splitlines()) == 3 and len(multi_out) <= 120
    assert "多余第四行" not in multi_out

    cross_line = response()
    cross_line["overall"]["job_summary"] = "要求熟练手写\n生产级 Python/FastAPI/React 代码"
    cross_line["overall"]["fit_summary"] = "具备生产级 n8n 工作流编排经验"
    cross_out = score(cross_line)
    assert cross_out["overall"]["job_summary"] == "该表述超出证据范围，需人工核实"
    assert cross_out["overall"]["fit_summary"] == "该表述超出证据范围，需人工核实"
    assert len(cross_out["guardrail_audit"]["forbidden_claim_hits"]) >= 2
