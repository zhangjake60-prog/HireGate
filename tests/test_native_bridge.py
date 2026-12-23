"""Unit tests for Chrome Native Messaging host and macOS installer."""

from __future__ import annotations

import io
import json
import os
import struct
import subprocess
from pathlib import Path
from typing import Any

import certifi
import httpx
import pytest

from app import jobs
from scripts import native_bridge

REPO_ROOT = Path(__file__).resolve().parents[1]


class FakeResponse:
    """Minimal httpx.Response-compatible stub for offline tests."""

    def __init__(self, status_code: int = 200, json_data: Any = None, text: str | None = None):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text is not None else json.dumps(json_data, ensure_ascii=False)

    def json(self) -> Any:
        if self._json_data is None and self.text:
            return json.loads(self.text)
        return self._json_data


class FakeHTTPClient:
    """Records constructor kwargs and HTTP calls, replaying scripted handlers."""

    def __init__(
        self,
        handler: Any,
        recorder: list[dict[str, Any]],
        **client_kwargs: Any,
    ):
        self._handler = handler
        self._recorder = recorder
        self.client_kwargs = client_kwargs
        self._recorder.append({"event": "init", "kwargs": client_kwargs})

    def __enter__(self) -> FakeHTTPClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self._recorder.append({"method": "POST", "url": url, "kwargs": kwargs})
        return self._handler("POST", url, kwargs)

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self._recorder.append({"method": "GET", "url": url, "kwargs": kwargs})
        return self._handler("GET", url, kwargs)


def _feishu_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "BRIDGE_TARGET_MODE": "feishu_inbox",
        "FEISHU_APP_ID": "cli_test_app_id",
        "FEISHU_APP_SECRET": "fake_app_secret_98765",
        "FEISHU_BITABLE_APP_TOKEN": "bascntest_app_token",
    }
    if extra:
        env.update(extra)
    return env


def test_native_framing_roundtrip_multibyte_utf8():
    payload = {
        "title": "高级后端工程师（Python/Go）",
        "company": "测试科技有限公司",
        "note": "薪资与技术栈匹配度高",
    }
    encoded = native_bridge.encode_native_message(payload)
    raw_json_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    (header_len,) = struct.unpack("<I", encoded[:4])
    assert header_len == len(raw_json_bytes)
    assert header_len > len(json.dumps(payload, ensure_ascii=False))
    assert encoded[4:] == raw_json_bytes

    decoded = native_bridge.read_native_message(io.BytesIO(encoded))
    assert decoded == payload


def test_native_framing_eof_and_error_cases():
    assert native_bridge.read_native_message(io.BytesIO(b"")) is None

    # Truncated 4-byte header
    with pytest.raises(ValueError, match="4 字节"):
        native_bridge.read_native_message(io.BytesIO(b"\x01\x00"))

    # Zero-length header
    with pytest.raises(ValueError, match="不能为 0"):
        native_bridge.read_native_message(io.BytesIO(struct.pack("<I", 0)))

    # Truncated body
    with pytest.raises(ValueError, match="截断"):
        native_bridge.read_native_message(io.BytesIO(struct.pack("<I", 20) + b'{"a":1}'))

    # Oversized incoming payload
    with pytest.raises(ValueError, match="超过上限"):
        native_bridge.read_native_message(
            io.BytesIO(struct.pack("<I", native_bridge.MAX_INCOMING_BYTES + 1))
        )

    # Invalid UTF-8
    bad_utf8 = b"\xff\xfe\xfd"
    with pytest.raises(ValueError, match="UTF-8"):
        native_bridge.read_native_message(
            io.BytesIO(struct.pack("<I", len(bad_utf8)) + bad_utf8)
        )

    # Invalid JSON
    bad_json = b"{not-json"
    with pytest.raises(ValueError, match="JSON"):
        native_bridge.read_native_message(
            io.BytesIO(struct.pack("<I", len(bad_json)) + bad_json)
        )

    # Non-object JSON root
    json_list = b"[1, 2, 3]"
    with pytest.raises(ValueError, match="JSON 对象"):
        native_bridge.read_native_message(
            io.BytesIO(struct.pack("<I", len(json_list)) + json_list)
        )

    # Oversized outgoing message (> 1 MiB)
    huge = {"title": "岗位", "text": "x" * (native_bridge.MAX_OUTGOING_BYTES + 10)}
    with pytest.raises(ValueError, match="1 MiB"):
        native_bridge.encode_native_message(huge)


def test_run_once_over_bytesio_buffers(tmp_path):
    token_dir = tmp_path / "data"
    token_dir.mkdir(parents=True)
    (token_dir / "api.token").write_text("test_local_token_1234567890\n", encoding="utf-8")

    recorder: list[dict[str, Any]] = []

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        return FakeResponse(200, {"job_id": "job_001"})

    req = {
        "title": "AI 应用工程师",
        "company": "示例公司",
        "text": "负责 LLM 应用开发与系统集成，要求熟悉 Python 与 FastAPI。",
    }
    in_buf = io.BytesIO(native_bridge.encode_native_message(req))
    out_buf = io.BytesIO()

    handled = native_bridge.run_once(
        in_buf,
        out_buf,
        repo_root=tmp_path,
        env_override={"BRIDGE_TARGET_MODE": "local_api"},
        client_factory=lambda **kw: FakeHTTPClient(handler, recorder, **kw),
    )
    assert handled is True

    out_buf.seek(0)
    resp = native_bridge.read_native_message(out_buf)
    assert resp == {
        "ok": True,
        "mode": "local_api",
        "record_id": "job_001",
        "job_id": "job_001",
    }

    # EOF returns False and writes nothing
    eof_out = io.BytesIO()
    assert native_bridge.run_once(io.BytesIO(b""), eof_out, repo_root=tmp_path) is False
    assert eof_out.getvalue() == b""

    # Malformed frame writes structured error response
    bad_in = io.BytesIO(struct.pack("<I", 3) + b"[1]")
    bad_out = io.BytesIO()
    assert native_bridge.run_once(bad_in, bad_out, repo_root=tmp_path) is True
    bad_out.seek(0)
    err_resp = native_bridge.read_native_message(bad_out)
    assert err_resp is not None
    assert err_resp["ok"] is False
    assert "JSON 对象" in err_resp["error"]


def test_shebang_check_env_smoke():
    script = REPO_ROOT / "scripts" / "native_bridge.py"
    expected_python = REPO_ROOT / ".venv" / "bin" / "python"

    proc = subprocess.run(
        [str(script), "--check-env"],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert os.path.realpath(data["python"]) == os.path.realpath(expected_python)


def test_sanitize_url_strips_sensitive_params_keeps_job_ids():
    dirty = (
        "https://jobs.example.org/detail/12345/?ejid=ej_998&jobId=j_42"
        "&token=abc&ka=boss_ka&lid=lid123&securityId=sec999"
        "&utm_source=bing&utm_medium=cpc&d_param=1&sec_x=2&auth_k=3&token_v=4"
        "&gclid=g1&fbclid=f1&timestamp=1700000000#section-top"
    )
    cleaned = native_bridge.sanitize_url(dirty)
    assert cleaned == "https://jobs.example.org/detail/12345?ejid=ej_998&jobId=j_42"
    assert native_bridge.sanitize_url("https://example.org/") == "https://example.org/"
    assert native_bridge.sanitize_url("  ") == ""
    assert native_bridge.sanitize_url(None) == ""


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://user:pass@example.org/job",
        "https://user@example.org/job",
        "ftp://example.org/job",
        "not-a-url",
    ],
)
def test_sanitize_url_rejects_unsafe_or_credentialed_urls(bad_url: str):
    with pytest.raises(ValueError, match="岗位链接格式不合法"):
        native_bridge.sanitize_url(bad_url)


def test_validate_payload_defaults_and_constraints():
    # Defaults level="A" and origin_source="web", url-only allowed
    valid = native_bridge.validate_payload(
        {
            "title": "  后端研发工程师  ",
            "url": "https://example.org/jobs/1/?utm_source=web",
        }
    )
    assert valid == {
        "title": "后端研发工程师",
        "company": "",
        "location": "",
        "salary": "",
        "level": "A",
        "origin_source": "web",
        "url": "https://example.org/jobs/1",
        "text": "",
        "note": "",
    }

    with pytest.raises(ValueError, match="JSON 对象"):
        native_bridge.validate_payload(["bad"])

    with pytest.raises(ValueError, match="title"):
        native_bridge.validate_payload({"title": "   ", "text": "正文"})

    with pytest.raises(ValueError, match="不能同时为空"):
        native_bridge.validate_payload({"title": "后端工程师"})

    with pytest.raises(ValueError, match="level"):
        native_bridge.validate_payload({"title": "后端", "text": "正文", "level": "B"})

    with pytest.raises(ValueError, match="title"):
        native_bridge.validate_payload({"title": "a" * 257, "text": "正文"})

    with pytest.raises(ValueError, match="salary"):
        native_bridge.validate_payload({"title": "后端", "text": "正文", "salary": "1" * 129})

    with pytest.raises(ValueError, match="note"):
        native_bridge.validate_payload({"title": "后端", "text": "正文", "note": "n" * 2001})

    with pytest.raises(ValueError, match="text"):
        native_bridge.validate_payload({"title": "后端", "text": "t" * 100001})


def test_feishu_inbox_auto_table_pagination_and_type1_field(monkeypatch):
    recorder: list[dict[str, Any]] = []

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return FakeResponse(200, {"code": 0, "tenant_access_token": "t-mock-tenant-token"})
        if url.endswith("/tables"):
            page_token = (kwargs.get("params") or {}).get("page_token")
            if not page_token:
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "data": {
                            "items": [{"table_id": "tbl_other", "name": "其他表"}],
                            "has_more": True,
                            "page_token": "page_2",
                        },
                    },
                )
            return FakeResponse(
                200,
                {
                    "code": 0,
                    "data": {
                        "items": [{"table_id": "tbl_inbox", "name": "云端岗位收件箱"}],
                        "has_more": False,
                    },
                },
            )
        if url.endswith("/tables/tbl_inbox/fields"):
            return FakeResponse(
                200,
                {
                    "code": 0,
                    "data": {
                        "items": [
                            {"field_name": "岗位名称", "type": 1},
                            {"field_name": "岗位链接", "type": 1},
                        ]
                    },
                },
            )
        if url.endswith("/tables/tbl_inbox/records"):
            return FakeResponse(
                200,
                {"code": 0, "data": {"record": {"record_id": "rec_inbox_123"}}},
            )
        raise AssertionError(f"Unexpected call: {method} {url}")

    monkeypatch.setattr(httpx, "Client", lambda **kw: FakeHTTPClient(handler, recorder, **kw))

    result = native_bridge.process_request(
        {
            "title": "资深 Python 工程师",
            "company": "未来科技",
            "location": "上海",
            "salary": "35-50K",
            "level": "S",
            "origin_source": "boss",
            "url": "https://example.org/job/99/?token=secret&jobId=99",
            "text": "负责核心后端服务研发与性能优化，熟练掌握 Python 与异步架构。",
            "note": "非常匹配",
        },
        env_override=_feishu_env(),
    )

    assert result == {"ok": True, "mode": "feishu_inbox", "record_id": "rec_inbox_123"}

    init_entry = next(item for item in recorder if item.get("event") == "init")
    assert init_entry["kwargs"]["trust_env"] is False
    assert init_entry["kwargs"]["verify"] == certifi.where()

    post_record = next(
        item for item in recorder if item.get("method") == "POST" and item["url"].endswith("/records")
    )
    fields = post_record["kwargs"]["json"]["fields"]
    assert set(fields.keys()) == {
        "岗位名称",
        "公司名称",
        "城市区域",
        "薪资",
        "级别",
        "来源平台",
        "岗位链接",
        "JD原文",
        "初筛备注",
    }
    assert "入库状态" not in fields
    assert fields["岗位链接"] == "https://example.org/job/99?jobId=99"

    serialized = json.dumps(result, ensure_ascii=False)
    for secret in ("cli_test_app_id", "fake_app_secret_98765", "bascntest_app_token", "t-mock-tenant-token"):
        assert secret not in serialized


def test_feishu_inbox_explicit_table_id_and_type15_url_field():
    recorder: list[dict[str, Any]] = []

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return FakeResponse(200, {"code": 0, "tenant_access_token": "t-mock-tenant-token"})
        if url.endswith("/tables"):
            raise AssertionError("/tables should not be called when FEISHU_INBOX_TABLE_ID is set")
        if url.endswith("/tables/tbl_direct/fields"):
            return FakeResponse(
                200,
                {"code": 0, "data": {"items": [{"field_name": "岗位链接", "type": 15}]}},
            )
        if url.endswith("/tables/tbl_direct/records"):
            return FakeResponse(
                200,
                {"code": 0, "data": {"record": {"record_id": "rec_direct_456"}}},
            )
        raise AssertionError(f"Unexpected call: {method} {url}")

    result = native_bridge.process_request(
        {
            "title": "AI Infra 工程师",
            "url": "https://example.org/job/777/?utm_medium=share",
            "text": "负责模型推理基础设施建设。",
        },
        env_override=_feishu_env({"FEISHU_INBOX_TABLE_ID": "tbl_direct"}),
        client_factory=lambda **kw: FakeHTTPClient(handler, recorder, **kw),
    )

    assert result == {"ok": True, "mode": "feishu_inbox", "record_id": "rec_direct_456"}
    post_record = next(
        item for item in recorder if item.get("method") == "POST" and item["url"].endswith("/records")
    )
    fields = post_record["kwargs"]["json"]["fields"]
    assert fields["岗位链接"] == {
        "link": "https://example.org/job/777",
        "text": "https://example.org/job/777",
    }
    assert "入库状态" not in fields

    # Also check type 15 omits "岗位链接" when URL is empty
    built_empty_url = native_bridge.build_feishu_fields(
        {
            "title": "无链接岗位",
            "company": "",
            "location": "",
            "salary": "",
            "level": "待定",
            "origin_source": "web",
            "url": "",
            "text": "正文内容",
            "note": "",
        },
        field_types={"岗位链接": 15},
    )
    assert "岗位链接" not in built_empty_url


def test_feishu_inbox_redacts_secrets_from_errors():
    recorder: list[dict[str, Any]] = []

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return FakeResponse(200, {"code": 0, "tenant_access_token": "t-mock-tenant-token"})
        if url.endswith("/tables"):
            return FakeResponse(
                400,
                text=(
                    "bad app bascntest_app_token with cli_test_app_id "
                    "secret=fake_app_secret_98765 token=t-mock-tenant-token"
                ),
            )
        raise AssertionError(f"Unexpected call: {method} {url}")

    result = native_bridge.process_request(
        {"title": "测试岗位", "text": "负责系统设计与核心研发。"},
        env_override=_feishu_env(),
        client_factory=lambda **kw: FakeHTTPClient(handler, recorder, **kw),
    )

    assert result["ok"] is False
    error_text = result["error"]
    assert "[REDACTED]" in error_text
    for secret in ("cli_test_app_id", "fake_app_secret_98765", "bascntest_app_token", "t-mock-tenant-token"):
        assert secret not in error_text


def test_local_api_payload_compatibility_with_submission_and_identify():
    validated = native_bridge.validate_payload(
        {
            "title": "平台架构师",
            "company": "云智科技有限公司",
            "location": "北京",
            "salary": "40-60K",
            "level": "S",
            "origin_source": "liepin",
            "url": "https://example.org/jobs/888/?utm_campaign=spring&jobId=888",
            "text": "负责高并发分布式系统设计与落地，要求具备 5 年以上后端经验。",
            "note": "团队核心岗位",
        }
    )
    payload = native_bridge.build_local_api_payload(validated)
    assert payload["channel"] == "n8n"

    submission = jobs.Submission.model_validate(payload)
    assert submission.channel == "n8n"
    key, url, digest, complete = jobs.identify(submission)
    assert key.startswith("url:https://example.org/jobs/888")
    assert url == "https://example.org/jobs/888?jobId=888"
    assert len(digest) == 64
    assert complete is True

    # Note omitted when appending would exceed 100000 characters
    long_text = "x" * 99990
    long_validated = native_bridge.validate_payload(
        {"title": "长文本岗位", "text": long_text, "note": "不能溢出"}
    )
    long_payload = native_bridge.build_local_api_payload(long_validated)
    assert len(long_payload["text"]) == 99990
    assert "初筛备注" not in long_payload["text"]


def test_local_api_process_request_and_secret_redaction(tmp_path):
    # Missing token file -> clear Chinese error
    missing_res = native_bridge.process_request(
        {"title": "后端工程师", "text": "熟悉 FastAPI 与 SQLite"},
        repo_root=tmp_path,
        env_override={"BRIDGE_TARGET_MODE": "local_api"},
    )
    assert missing_res["ok"] is False
    assert "api.token" in missing_res["error"]

    # Valid token file
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "api.token").write_text("test_local_token_1234567890\n", encoding="utf-8")

    recorder: list[dict[str, Any]] = []

    def ok_handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        return FakeResponse(200, {"job_id": "job_local_99"})

    ok_res = native_bridge.process_request(
        {"title": "后端工程师", "text": "熟悉 FastAPI 与 SQLite"},
        repo_root=tmp_path,
        env_override={"BRIDGE_TARGET_MODE": "local_api"},
        client_factory=lambda **kw: FakeHTTPClient(ok_handler, recorder, **kw),
    )
    assert ok_res == {
        "ok": True,
        "mode": "local_api",
        "record_id": "job_local_99",
        "job_id": "job_local_99",
    }

    init_entry = next(item for item in recorder if item.get("event") == "init")
    assert init_entry["kwargs"]["trust_env"] is False
    post_entry = next(item for item in recorder if item.get("method") == "POST")
    assert post_entry["url"] == "http://127.0.0.1:8000/api/v1/jobs/submit"
    assert post_entry["kwargs"]["headers"]["Authorization"] == "Bearer test_local_token_1234567890"
    assert "test_local_token_1234567890" not in json.dumps(ok_res)

    # Error response echoing Bearer token must be redacted
    def err_handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        return FakeResponse(401, text="invalid auth Bearer test_local_token_1234567890")

    err_res = native_bridge.process_request(
        {"title": "后端工程师", "text": "熟悉 FastAPI 与 SQLite"},
        repo_root=tmp_path,
        env_override={"BRIDGE_TARGET_MODE": "local_api"},
        client_factory=lambda **kw: FakeHTTPClient(err_handler, [], **kw),
    )
    assert err_res["ok"] is False
    assert "[REDACTED]" in err_res["error"]
    assert "test_local_token_1234567890" not in err_res["error"]


def test_install_chrome_bridge_script_smoke_and_validation(tmp_path):
    installer = REPO_ROOT / "scripts" / "install_chrome_bridge.sh"
    valid_ext_id = "a" * 32

    proc = subprocess.run(
        [str(installer), valid_ext_id, "--target-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "安装成功" in proc.stdout

    manifest_path = tmp_path / "com.hiregate.bridge.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest == {
        "name": "com.hiregate.bridge",
        "description": "HireGate Chrome Native Messaging Bridge",
        "path": str(REPO_ROOT / "scripts" / "native_bridge.py"),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{valid_ext_id}/"],
    }
    assert os.access(manifest["path"], os.X_OK)

    for bad_id in ("abc", "A" * 32, "q" * 32, "1" * 32):
        bad_proc = subprocess.run(
            [str(installer), bad_id, "--target-dir", str(tmp_path)],
            capture_output=True,
            text=True,
        )
        assert bad_proc.returncode != 0
        assert "32 位小写字母" in bad_proc.stderr


def test_load_config_preserves_literal_dollar_without_interpolation(tmp_path, monkeypatch):
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    monkeypatch.setenv("VAR", "should_not_expand")
    (tmp_path / ".env").write_text(
        "FEISHU_APP_SECRET=fake_secret_$VAR_${VAR}_123\n",
        encoding="utf-8",
    )

    cfg = native_bridge.load_config(repo_root=tmp_path)
    assert cfg["FEISHU_APP_SECRET"] == "fake_secret_$VAR_${VAR}_123"


@pytest.mark.parametrize(
    ("raw_source", "expected"),
    [
        ("lagou", "lagou"),
        ("LAGOU", "lagou"),
        ("拉勾", "lagou"),
        ("拉勾网", "lagou"),
        ("拉勾招聘", "lagou"),
        ("zhilian", "zhilian"),
        ("ZHILIAN", "zhilian"),
        ("zhaopin", "zhilian"),
        ("智联", "zhilian"),
        ("智联招聘", "zhilian"),
        ("boss", "boss"),
        ("BOSS直聘", "boss"),
        ("boss 直聘", "boss"),
        ("zhipin", "boss"),
        ("直聘", "boss"),
        ("liepin", "liepin"),
        ("猎聘", "liepin"),
        ("猎聘网", "liepin"),
        ("maimai", "maimai"),
        ("脉脉", "maimai"),
        ("web", "web"),
        ("其他网页", "web"),
        ("其他", "web"),
        ("  ", "web"),
        (None, "web"),
        ("v2ex", "v2ex"),
    ],
)
def test_normalize_origin_source_aliases_and_custom_values(
    raw_source: str | None,
    expected: str,
):
    assert native_bridge.normalize_origin_source(raw_source) == expected


def test_sanitize_url_lg_and_zp_tracking_params():
    lg_dirty = (
        "https://www.lagou.com/wn/jobs/10234567.html?positionId=10234567"
        "&show=1&fromSearch=true&labelWords=hot&lg_source=rec&utm_source=pc&token=tok123"
    )
    assert (
        native_bridge.sanitize_url(lg_dirty)
        == "https://www.lagou.com/wn/jobs/10234567.html?positionId=10234567"
    )

    zhilian_dirty = (
        "https://www.zhaopin.com/jobdetail/CCL1023456J40123456.htm"
        "?jobNumber=CCL1023456J40123456&refcode=4019&srccode=401901"
        "&preactionid=act_1&ssidkey=ss_9&ssid=s1&actionid=a1"
        "&searchid=s2&search_id=s3&trackid=t1&track_id=t2&reqid=r1&req_id=r2"
        "&zp_channel=app&jobsource=sou_pc"
    )
    assert (
        native_bridge.sanitize_url(zhilian_dirty)
        == "https://www.zhaopin.com/jobdetail/CCL1023456J40123456.htm?jobNumber=CCL1023456J40123456"
    )


def test_lg_and_zhilian_feishu_and_local_api_compatibility():
    lg_rec = native_bridge.validate_payload(
        {
            "title": "高级产品经理",
            "company": "星辰科技有限公司",
            "location": "北京 · 朝阳",
            "salary": "30-45K",
            "level": "S",
            "origin_source": "拉勾招聘",
            "url": "https://www.lagou.com/wn/jobs/10234567.html?positionId=10234567&show=1&lg_track=1",
            "text": "负责 B 端招聘产品规划与核心流程优化，具备 5 年以上互联网产品经验。",
            "note": "拉勾渠道重点岗位",
        }
    )
    assert lg_rec["origin_source"] == "lagou"
    assert lg_rec["url"] == "https://www.lagou.com/wn/jobs/10234567.html?positionId=10234567"

    lg_feishu = native_bridge.build_feishu_fields(lg_rec)
    assert lg_feishu["来源平台"] == "lagou"
    assert lg_feishu["岗位链接"] == "https://www.lagou.com/wn/jobs/10234567.html?positionId=10234567"

    lg_local = native_bridge.build_local_api_payload(lg_rec)
    lg_sub = jobs.Submission.model_validate(lg_local)
    assert lg_sub.origin_source == "lagou"

    zhilian_validated = native_bridge.validate_payload(
        {
            "title": "资深 Java 开发工程师",
            "company": "云海数科",
            "location": "上海 · 浦东",
            "salary": "28-42K",
            "level": "A",
            "origin_source": "智联招聘",
            "url": "https://www.zhaopin.com/jobdetail/CCL1023456J40123456.htm?jobNumber=CCL1023456J40123456&refcode=4019&zp_from=pc",
            "text": "负责核心交易链路后端架构设计与性能调优，熟练掌握 Spring Cloud 与分布式缓存。",
            "note": "智联岗位",
        }
    )
    assert zhilian_validated["origin_source"] == "zhilian"
    assert (
        zhilian_validated["url"]
        == "https://www.zhaopin.com/jobdetail/CCL1023456J40123456.htm?jobNumber=CCL1023456J40123456"
    )

    zhilian_feishu = native_bridge.build_feishu_fields(zhilian_validated)
    assert zhilian_feishu["来源平台"] == "zhilian"

    zhilian_local = native_bridge.build_local_api_payload(zhilian_validated)
    zhilian_sub = jobs.Submission.model_validate(zhilian_local)
    assert zhilian_sub.origin_source == "zhilian"


def test_extension_manifest_permissions_and_host_permissions():
    manifest_path = REPO_ROOT / "extension" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert manifest["permissions"] == [
        "sidePanel",
        "activeTab",
        "tabs",
        "scripting",
        "nativeMessaging",
    ]

    forbidden = {"cookies", "webRequest", "<all_urls>"}
    assert forbidden.isdisjoint(set(manifest["permissions"]))
    assert forbidden.isdisjoint(set(manifest["host_permissions"]))

    assert manifest["host_permissions"] == [
        "https://*.zhipin.com/*",
        "https://*.liepin.com/*",
        "https://*.maimai.cn/*",
        "https://*.lagou.com/*",
        "https://*.zhaopin.com/*",
    ]
