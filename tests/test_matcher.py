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


def response(**overrides):
    data = {
        "schema_version": "eval.v2",
        "decision": "STRONG_APPLY",
        "work_summary": "搭建企业 AI 工作流并推进上线验收",
        "watch_note": "",
        "evidence_ids": ["EV-01"],
        "hard_gap": False,
    }
    data.update(overrides)
    return data


def score(data, text=""):
    return matcher.score_extraction(json.dumps(data, ensure_ascii=False), text, matcher.run_pre_filter(text), PROFILE)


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


def test_prompt_uses_compact_v2_schema_and_profile_projection():
    prompt = matcher.system_prompt(PROFILE)
    schema_section, _, profile_section = prompt.partition("\n事实档案\n")
    assert all(token in schema_section for token in ("eval.v2", "work_summary", "watch_note", "hard_gap", "evidence_ids"))
    assert all(token not in prompt for token in (
        "dim_score", "fit_summary", "pitch_angles", "verifiable_artifacts",
        "target_level_after_hiregate", "execution_mode", "project_or_org", "my_role",
    ))
    assert PROFILE["profile_version"] in profile_section
    assert "forbidden_claims" in profile_section and "ai_boundary" in profile_section
    full_profile_json = json.dumps(PROFILE, ensure_ascii=False, sort_keys=True)
    assert len(profile_section) < len(full_profile_json) * 0.8

    # Partial test profiles without optional metadata keys must serialize safely.
    partial = matcher.system_prompt({"evidence_items": [{"evidence_id": "EV-01", "level": "L4"}]})
    assert "EV-01" in partial and "eval.v2" in partial


def test_audit_validates_evidence_without_redacting_summary_or_watch_note():
    data = response(
        decision="APPLY",
        evidence_ids=["EV-06", "EV-forged", "EV-06", "EV-01"],
        work_summary="熟练手写生产级 Python/FastAPI/React 代码",
        watch_note="具备生产级 n8n 工作流编排或运维经验",
    )
    result = score(data)
    audit = result["guardrail_audit"]
    assert result["schema_version"] == "eval.v2"
    assert result["eval_status"] == "SCORED"
    assert result["dimensions"] == []
    assert result["track_a_score"] is result["track_b_score"] is result["primary_score"] is result["score"] is None
    assert (result["track_a_decision"], result["track_b_decision"]) == ("APPLY", "APPLY")
    assert audit["invalid_evidence_ids"] == ["EV-forged"]
    assert audit["l0_or_ev99_ids"] == []
    assert audit["downgrades"] == []
    assert audit["forbidden_claim_hits"] == []
    assert result["overall"] == {
        "job_summary": "熟练手写生产级 Python/FastAPI/React 代码",
        "fit_summary": "",
        "card_risk_line": "具备生产级 n8n 工作流编排或运维经验",
        "pitch_angles": [],
    }
    assert result["matched_evidence_ids"] == ["EV-01", "EV-06"]
    assert result["evidence_levels"] == {"EV-01": "L4", "EV-06": "L2"}


def test_empty_watch_note_stays_empty_and_unscored_emits_v2():
    for note in ("", "   "):
        result = score(response(watch_note=note))
        assert result["eval_status"] == "SCORED"
        assert result["overall"]["card_risk_line"] == ""
    omitted = response()
    del omitted["watch_note"]
    assert score(omitted)["overall"]["card_risk_line"] == ""

    err = matcher.unscored(matcher.run_pre_filter(""), "测试错误")
    assert err["schema_version"] == "eval.v2"
    assert err["eval_status"] == matcher.TECH_ERROR
    assert err["track_a_decision"] == err["track_b_decision"] == "TECH_REVIEW"
    assert err["overall"]["job_summary"] == "" and err["overall"]["fit_summary"] == ""


def test_badges_rank_by_actual_level_then_id_and_exclude_l0_and_l1():
    extra_l5 = {"evidence_id": "EV-20", "level": "L5", "forbidden_claims": []}
    extra_l1 = {"evidence_id": "EV-21", "level": "L1", "forbidden_claims": []}
    profile = {**PROFILE, "evidence_items": [*PROFILE["evidence_items"], extra_l5, extra_l1]}

    data = response(evidence_ids=["EV-06", "EV-07", "EV-02", "EV-05", "EV-10", "EV-21", "EV-20", "EV-01"])
    result = matcher.score_extraction(json.dumps(data, ensure_ascii=False), "", matcher.run_pre_filter(""), profile)
    assert result["matched_evidence_ids"] == ["EV-20", "EV-01", "EV-02", "EV-07", "EV-05", "EV-06", "EV-10"]
    assert set(result["evidence_levels"]) == set(result["matched_evidence_ids"])
    assert "EV-21" not in result["evidence_levels"]
    assert result["track_a_decision"] == "STRONG_APPLY"

    with_l0 = response(evidence_ids=["EV-01", "EV-12"])
    l0_result = matcher.score_extraction(json.dumps(with_l0, ensure_ascii=False), "", matcher.run_pre_filter(""), profile)
    assert l0_result["matched_evidence_ids"] == ["EV-01"]
    assert "EV-12" not in l0_result["evidence_levels"]
    assert l0_result["guardrail_audit"]["l0_or_ev99_ids"] == ["EV-12"]
    assert l0_result["track_a_decision"] == l0_result["track_b_decision"] == "SKIP"


def test_real_deterministic_downgrades(local_jds):
    for index, expected_decision, expected_reason in [
        (1, "REVIEW", "business_years"),
        (3, "SKIP", "hard_backend_dev"),
        (4, "REVIEW", "strict_coding"),
        (6, "REVIEW", "strict_coding"),
    ]:
        result = score(response(decision="STRONG_APPLY"), local_jds[index - 1]["jd_text"])
        assert result["track_a_score"] is result["track_b_score"] is None
        assert result["track_a_decision"] == result["track_b_decision"] == expected_decision
        assert expected_reason in result["guardrail_audit"]["downgrades"]


def test_deterministic_downgrades_and_optional_clause_exemption():
    # Hard skip triggers force SKIP regardless of model optimism.
    hard_gap = score(response(decision="STRONG_APPLY", hard_gap=True))
    assert hard_gap["track_a_decision"] == hard_gap["track_b_decision"] == "SKIP"
    assert "hard_gap" in hard_gap["guardrail_audit"]["downgrades"]

    ev99 = score(response(decision="APPLY", evidence_ids=["EV-01", "EV-99"]))
    assert ev99["track_a_decision"] == ev99["track_b_decision"] == "SKIP"
    assert ev99["guardrail_audit"]["l0_or_ev99_ids"] == ["EV-99"]
    assert "l0_or_ev99" in ev99["guardrail_audit"]["downgrades"]

    k8s = score(response(decision="STRONG_APPLY"), "要求独立运维 Kubernetes 生产集群。")
    assert k8s["track_a_decision"] == k8s["track_b_decision"] == "SKIP"
    assert "hard_backend_dev" in k8s["guardrail_audit"]["downgrades"]

    backend = score(response(decision="APPLY"), "要求计算机专业本科，具备3年以上后端开发经验。")
    assert backend["track_a_decision"] == backend["track_b_decision"] == "SKIP"
    assert "hard_backend_dev" in backend["guardrail_audit"]["downgrades"]

    # Soft review triggers downgrade STRONG_APPLY/APPLY to REVIEW, never upgrading SKIP.
    for text, reason in [
        ("必须有三年以上 ToB 现场交付经验。", "business_years"),
        ("要求有3年及以上ERP系统实施经验。", "business_years"),
        ("要求独立手写算法，负责慢 SQL 调优。", "strict_coding"),
    ]:
        for optimistic in ("STRONG_APPLY", "APPLY"):
            downgraded = score(response(decision=optimistic), text)
            assert downgraded["track_a_decision"] == downgraded["track_b_decision"] == "REVIEW"
            assert reason in downgraded["guardrail_audit"]["downgrades"]
        kept_skip = score(response(decision="SKIP"), text)
        assert kept_skip["track_a_decision"] == kept_skip["track_b_decision"] == "SKIP"
        assert kept_skip["guardrail_audit"]["downgrades"] == []

    # Optional/bonus sections must not trigger downgrades.
    optional = "任职要求：负责产品设计。加分项：\n3年以上ERP实施经验\n独立手写算法，慢 SQL 调优。\n独立运维 Kubernetes 生产集群。"
    exempt = score(response(decision="STRONG_APPLY"), optional)
    assert exempt["track_a_decision"] == exempt["track_b_decision"] == "STRONG_APPLY"
    assert exempt["guardrail_audit"]["downgrades"] == []


@pytest.mark.parametrize(("update", "expected_field"), [
    ({"schema_version": "eval.v1"}, "schema_version"),
    ({"decision": "MAYBE"}, "decision"),
    ({"work_summary": ""}, "work_summary"),
    ({"work_summary": "   \t\n"}, "work_summary"),
    ({"work_summary": "https://example.org/only-url"}, "work_summary"),
    ({"work_summary": "。"}, "work_summary"),
    ({"work_summary": "字" * 161}, "work_summary"),
    ({"watch_note": "字" * 161}, "watch_note"),
    ({"watch_note": 123}, "watch_note"),
    ({"hard_gap": "true"}, "hard_gap"),
    ({"hard_gap": 1}, "hard_gap"),
    ({"evidence_ids": "EV-01"}, "evidence_ids"),
    ({"evidence_ids": [123]}, "evidence_ids.0"),
])
def test_strict_schema_rejects_invalid_v2_payloads(update, expected_field):
    result = score({**response(), **update})
    assert result["eval_status"] == matcher.TECH_ERROR
    assert result["track_a_decision"] == result["track_b_decision"] == "TECH_REVIEW"
    assert result["primary_score"] is None
    assert "eval.v2" in result["tech_error_reason"]
    assert expected_field in result["tech_error_reason"]


def test_malformed_json_error_is_desensitized():
    malformed = '{"work_summary": "SENSITIVE_RAW_TEXT_DO_NOT_LEAK", "broken'
    result = matcher.score_extraction(malformed, "", matcher.run_pre_filter(""), PROFILE)
    assert result["eval_status"] == matcher.TECH_ERROR
    assert result["track_a_decision"] == result["track_b_decision"] == "TECH_REVIEW"
    assert "eval.v2" in result["tech_error_reason"]
    assert "json:json_invalid" in result["tech_error_reason"]
    assert "SENSITIVE_RAW_TEXT_DO_NOT_LEAK" not in result["tech_error_reason"]


def test_long_sentences_are_preserved_up_to_160_chars():
    summary_55 = "负责搭建企业智能体工作流平台，对接多业务系统并推进上线验收，持续优化知识库检索准确率与日常运行稳定性和响应效率。"
    watch_55 = "要求三年以上B端AI项目交付经验，需熟悉复杂多系统集成与跨部门协同，同时能适应短期出差和较快节奏的迭代工作安排。"
    assert len(summary_55) == 56
    assert len(watch_55) == 56

    result = score(response(work_summary=summary_55, watch_note=watch_55))
    assert result["eval_status"] == "SCORED"
    assert result["tech_error_reason"] is None
    assert result["overall"]["job_summary"] == summary_55.rstrip("。")
    assert result["overall"]["card_risk_line"] == watch_55.rstrip("。")
    assert "…" not in result["overall"]["job_summary"]
    assert "…" not in result["overall"]["card_risk_line"]

    summary_160 = ("负责搭建企业级多智能体工作流编排与工具调用平台，" * 6 + "推进上线验收与稳定性保障" * 2)[:159] + "。"
    watch_160 = ("要求具备复杂业务系统集成与自动化测试交付实战经验，" * 6 + "需在面试核实驻场比例" * 2)[:159] + "。"
    assert len(summary_160) == 160
    assert len(watch_160) == 160
    long_result = score(response(work_summary=summary_160, watch_note=watch_160))
    assert long_result["eval_status"] == "SCORED"
    assert long_result["overall"]["job_summary"] == summary_160[:-1]
    assert long_result["overall"]["card_risk_line"] == watch_160[:-1]

    with_pii = score(response(
        work_summary="负责企业智能体工作流平台上线验收，详情见 https://example.org/jd，投递邮箱：hr@secret.com。",
        watch_note="需熟悉多系统联调，联系人张三，手机 13987654321，微信号 hr_wx9988。",
    ))
    assert with_pii["eval_status"] == "SCORED"
    assert "负责企业智能体工作流平台上线验收" in with_pii["overall"]["job_summary"]
    assert "需熟悉多系统联调" in with_pii["overall"]["card_risk_line"]
    assert all(
        secret not in json.dumps(with_pii["overall"], ensure_ascii=False)
        for secret in ("hr@secret.com", "https://example.org/jd", "张三", "13987654321", "hr_wx9988")
    )


def test_relaxed_ingress_defaults_nulls_and_ignores_extra_fields():
    payload = {
        "decision": "APPLY",
        "work_summary": "搭建企业 AI 工作流并推进上线验收",
        "watch_note": None,
        "evidence_ids": None,
        "score": 95,
        "dimensions": [],
        "extra_note": "ignored",
    }
    result = score(payload)
    assert result["eval_status"] == "SCORED"
    assert result["schema_version"] == "eval.v2"
    assert result["tech_error_reason"] is None
    assert result["track_a_decision"] == result["track_b_decision"] == "APPLY"
    assert result["overall"]["card_risk_line"] == ""
    assert result["matched_evidence_ids"] == []


def test_watch_note_risk_phrases_are_preserved_verbatim():
    note = "需独立手写SQL/前端/后端代码，缺大型ERP实施经验"
    result = score(response(decision="REVIEW", watch_note=note))
    assert result["eval_status"] == "SCORED"
    assert result["overall"]["card_risk_line"] == note
    assert result["guardrail_audit"]["forbidden_claim_hits"] == []
    assert "该表述超出证据范围，需人工核实" not in result["overall"]["job_summary"]
    assert "该表述超出证据范围，需人工核实" not in result["overall"]["card_risk_line"]


def test_deterministic_skip_downgrades_keep_watch_note_intact():
    ev99_note = "缺大型ERP实施经验"
    ev99 = score(response(decision="STRONG_APPLY", evidence_ids=["EV-01", "EV-99"], watch_note=ev99_note))
    assert ev99["track_a_decision"] == ev99["track_b_decision"] == "SKIP"
    assert "l0_or_ev99" in ev99["guardrail_audit"]["downgrades"]
    assert ev99["overall"]["card_risk_line"] == ev99_note

    backend_note = "需独立手写SQL/前端/后端代码"
    backend = score(
        response(decision="APPLY", watch_note=backend_note),
        "要求计算机专业本科，具备3年以上后端开发经验。",
    )
    assert backend["track_a_decision"] == backend["track_b_decision"] == "SKIP"
    assert "hard_backend_dev" in backend["guardrail_audit"]["downgrades"]
    assert backend["overall"]["card_risk_line"] == backend_note

    k8s_note = "要求独立运维K8s生产集群"
    k8s = score(response(decision="STRONG_APPLY", watch_note=k8s_note), "要求独立运维 Kubernetes 生产集群。")
    assert k8s["track_a_decision"] == k8s["track_b_decision"] == "SKIP"
    assert "hard_backend_dev" in k8s["guardrail_audit"]["downgrades"]
    assert k8s["overall"]["card_risk_line"] == k8s_note


def test_markdown_fenced_json_parses_as_scored():
    payload = json.dumps(response(decision="APPLY", watch_note="要求3年以上行业经验"), ensure_ascii=False)
    for wrapped in (f"```json\n{payload}\n```", f"  ```JSON\r\n{payload}\r\n```  ", f"```\n{payload}\n```"):
        result = matcher.score_extraction(wrapped, "", matcher.run_pre_filter(""), PROFILE)
        assert result["eval_status"] == "SCORED"
        assert result["track_a_decision"] == result["track_b_decision"] == "APPLY"
        assert result["track_a_score"] is result["track_b_score"] is None
        assert result["overall"]["card_risk_line"] == "要求3年以上行业经验"


def test_config_default_timeout_and_dotenv_call_limit(tmp_path, monkeypatch):
    assert config.LLMConfig().timeout_seconds == 60
    (tmp_path / ".env").write_text("LLM_BUDGET_CALLS=12\n", encoding="utf-8")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("LLM_BUDGET_CALLS", "placeholder")
    monkeypatch.delenv("LLM_BUDGET_CALLS")
    assert config.llm_call_limit() == 12
