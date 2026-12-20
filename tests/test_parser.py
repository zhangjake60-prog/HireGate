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
