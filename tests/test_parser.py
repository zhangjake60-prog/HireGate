import pytest

from app.parse_jds import parse_jds


def test_lossless_and_blind_fields(tmp_path):
    path = tmp_path / "day1_jds_10.md"
    first = "  招聘：要求 3 年，不要求硕士。\t\r\n\r\n# 标题不是元数据\r\n  \r\n"
    second = "\n无年限要求，优先但不强制。\n"
    data = ("## JD 01\r\n- 来源：原始平台\r\n- **人工盲标**：必须看\r\n"
            "<<<JD正文开始>>>\r\n" + first + "<<<JD正文结束>>>\r\n"
            "理由：保留否定词\r\n---\r\n## JD-02\n公司: B\n"
            "<<<JD正文开始>>>\n" + second + "<<<JD正文结束>>>\n"
            "### 盲标\n- 意愿: 略过\n自定义字段：A:B\n")
    path.write_bytes(data.encode())
    a, b = parse_jds(path)
    assert [a["jd_text"], b["jd_text"]] == [first, second]
    assert a["blind_labels"] == {"人工盲标": "必须看", "理由": "保留否定词"}
    assert b["blind_labels"] == {"意愿": "略过", "自定义字段": "A:B"}
    assert a["fields"]["来源"] == "原始平台" and b["fields"]["公司"] == "B"
    assert "标题" not in a["fields"] and "公司" not in a["fields"]


def test_bad_markers(tmp_path):
    path = tmp_path / "bad.md"
    for text in ("无标记", "<<<JD正文开始>>>\n正文", "<<<JD正文结束>>>\n<<<JD正文开始>>>"):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            parse_jds(path)


def test_day1_template_skips_preamble_and_normalizes_parenthetical_colon_keys(tmp_path):
    path = tmp_path / "day1_jds_10.md"
    jd1_body = "岗位职责：\n1. 负责企业 AI 工作流与客户需求调研。\n2. 熟悉 Python 与 HTTP API。\n"
    jd2_body = "岗位职责：\n负责底层 C++ 引擎优化与模型预训练。\n"
    data = (
        "# Day 1 杭州 10 条真实 JD 样本\n\n"
        "## 零、Day 1 供给验证速记\n"
        "- 采集日期：2026-12-20\n"
        "- 城市：杭州\n"
        "- 搜索关键词（示例：AI解决方案 / FDE）：AI 应用工程师 / 工作流\n"
        "- 供给验证结论：杭州有效岗位供给充足\n\n"
        "---\n\n"
        "## JD-01：某杭州科技 · AI 解决方案工程师\n"
        "- 来源平台（Boss / 猎聘：原招聘渠道）：Boss直聘\n"
        "- 岗位链接（如有：原始URL）：https://www.zhipin.com/job_detail/001.html\n"
        "- 薪资范围（税前：月薪）：15-25K\n"
        "<<<JD正文开始>>>\n"
        + jd1_body
        + "<<<JD正文结束>>>\n"
        "- 我的盲标结论（三选一：值得跟进 / 待核实 / 不考虑）：值得跟进\n"
        "- 盲标理由（写1-2句：核心原因）：贴合 AI 工作流与 L4 交付背景\n\n"
        "---\n\n"
        "## JD-02：某算法厂 · 底层算法工程师\n"
        "- 来源平台（Boss / 猎聘：原招聘渠道）：猎聘\n"
        "- **是否硬冲突（二选一：是 / 否）**：是\n"
        "<<<JD正文开始>>>\n"
        + jd2_body
        + "<<<JD正文结束>>>\n"
        "- 我的盲标结论（三选一：值得跟进 / 待核实 / 不考虑）：\n"
        "- 盲标理由（写1-2句：核心原因）：涉及底层 C++ 与模型预训练\n"
    )
    path.write_text(data, encoding="utf-8")
    jd1, jd2 = parse_jds(path)

    assert jd1["jd_text"] == jd1_body
    assert jd2["jd_text"] == jd2_body

    # Preamble block must NOT pollute JD-01 fields or blind_labels
    for polluted in ("采集日期", "城市", "搜索关键词", "供给验证结论"):
        assert polluted not in jd1["fields"]
        assert polluted not in jd1["blind_labels"]

    # Parenthetical hints with inner colons are stripped cleanly from keys and never leak into values
    assert jd1["fields"] == {
        "来源平台": "Boss直聘",
        "岗位链接": "https://www.zhipin.com/job_detail/001.html",
        "薪资范围": "15-25K",
        "我的盲标结论": "值得跟进",
        "盲标理由": "贴合 AI 工作流与 L4 交付背景",
    }
    assert jd1["blind_labels"] == {
        "我的盲标结论": "值得跟进",
        "盲标理由": "贴合 AI 工作流与 L4 交付背景",
    }
    assert all("（" not in k and "三选一" not in k for k in jd1["fields"])
    assert all("三选一" not in str(v) for v in jd1["fields"].values())

    assert jd2["fields"]["是否硬冲突"] == "是"
    assert jd2["blind_labels"]["我的盲标结论"] == ""
    assert jd2["blind_labels"]["盲标理由"] == "涉及底层 C++ 与模型预训练"
