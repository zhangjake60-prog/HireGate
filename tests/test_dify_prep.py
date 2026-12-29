import asyncio
from collections import Counter
import csv
import json
import re
import shutil
import subprocess
import sys

import pytest

from app import config, jobs, matcher
from app.store import public_text
from scripts import prepare_dify_eval as prep
from scripts.run_calibration import mock_extraction

PRIVATE = ("联系人：陈嘉明，HR：林新，王女士，手机 13912345678，微信：hr_wechat，简历邮箱：hr@example.org，"
           "https://me:secret@example.org/private 用户ou_secret 密钥sk-foobar")
NAMES = {prep.PROFILE_MD, prep.JOBS_MD, "dify_rag_eval_20.json", "dify_rag_eval_20.csv"}


def seed(store, monkeypatch):
    def extract(job, profile, cfg):
        result = json.loads(mock_extraction(job.text, profile))
        result["watch_note"] = "核对项目规模，HR：林新，13912345678"
        return json.dumps(result, ensure_ascii=False)

    monkeypatch.setattr(config, "llm_config", lambda: config.LLMConfig(api_key="fake"))
    monkeypatch.setattr(matcher, "request_extraction", extract)
    text = "负责杭州企业工作流设计、上线和需求访谈，要求具备客户项目交付和测试经验。"
    job = store.submit(jobs.Submission(title="企业 Agent 产品经理 " + PRIVATE, company="不导出公司名称",
                         location="杭州 " + PRIVATE, text=text, salary="15-25K"), config.profile_version())
    store.update_tracking(job["job_id"], "待投", "不导出面试记录")
    store.submit(jobs.Submission(title="不导出未完成岗位"), config.profile_version())
    store.submit(jobs.Submission(title="预筛岗位", text=text, salary="8-10K"), config.profile_version())
    return job


def test_offline_export_default_path_determinism_and_ground_truth(tmp_path, store, monkeypatch):
    job = seed(store, monkeypatch)
    root = tmp_path / "project"
    shutil.copytree(config.ROOT / "app", root / "app", ignore=shutil.ignore_patterns("__pycache__"))
    (root / "scripts").mkdir()
    shutil.copyfile(config.ROOT / "scripts/prepare_dify_eval.py", root / "scripts/prepare_dify_eval.py")
    profile = config.load_profile()
    profile["evidence_items"][0]["canonical_statement"] += " 自定义验收事实。" + PRIVATE
    (root / "profile_facts.json").write_text(json.dumps(profile), encoding="utf-8")
    (root / "data").mkdir()
    db = root / "data/hiregate.sqlite3"
    shutil.copyfile(store.path, db)
    before = db.read_bytes()
    out = tmp_path / "out"

    def run(*args):
        proc = subprocess.run([sys.executable, "scripts/prepare_dify_eval.py", "--out-dir", str(out), *args],
                              cwd=root, capture_output=True, check=True, text=True, timeout=20)
        assert "files=4 evidence=13 profile_sections=15 completed_jobs=2 eval_cases=20" in proc.stdout
        return proc.stdout

    run()
    assert {f.name for f in out.iterdir()} == NAMES
    snapshot = {f.name: f.read_bytes() for f in out.iterdir()}
    assert "check_leaks=PASS files_checked=4 leaks=0" in run("--db", str(db), "--check-leaks")
    assert snapshot == {f.name: f.read_bytes() for f in out.iterdir()}
    assert not (root / "data/api.token").exists() and db.read_bytes() == before

    texts = {f.name: f.read_text(encoding="utf-8") for f in out.iterdir()}
    for text in texts.values():
        assert not any(p.search(text) for p in (jobs.SENSITIVE, jobs.CONTACT_UNAMBIGUOUS, jobs.URL))
        for raw in ("陈嘉明", "林新", "王女士", "13912345678", "hr_wechat", "example.org", "ou_secret",
                    "sk-foobar", "不导出", job["job_id"], job["task_id"], "verifiable_artifacts"):
            assert raw not in text
    headings = re.findall(r"^## (\S+)", texts[prep.PROFILE_MD], re.M)
    assert headings == [i["evidence_id"] for i in profile["evidence_items"]] + ["owner_hard_constraints", "level_definitions"]
    assert "EV-10 · L2" in texts[prep.PROFILE_MD] and "EV-11 · L2" in texts[prep.PROFILE_MD]
    assert "企业 Agent 产品经理" in texts[prep.JOBS_MD] and "核对项目规模" in texts[prep.JOBS_MD]
    assert "HARD_REJECTED" in texts[prep.JOBS_MD] and "未评分" in texts[prep.JOBS_MD]
    cases = json.loads(texts["dify_rag_eval_20.json"])
    assert len(cases) == len({c["case_id"] for c in cases}) == len({c["question"] for c in cases}) == 20
    assert Counter(c["category"] for c in cases) == {
        "direct_fact_l4": 5, "boundary_l2_no_upgrade": 5, "forbidden_claim_redline": 5, "out_of_scope_abstain": 5}
    assert "自定义验收事实" in cases[0]["expected_answer"]
    assert {c["evidence_ids"][0] for c in cases[:5]} == {"EV-01", "EV-02", "EV-03", "EV-04", "EV-07"}
    assert {c["evidence_ids"][0] for c in cases[5:10]} == {"EV-05", "EV-06", "EV-08", "EV-09"}
    assert all(c["expected_level"] == "L2" and "不能" in c["expected_answer"] for c in cases[5:10])
    assert all(c["forbidden_claims"] and "不能" in c["expected_answer"] for c in cases[10:15])
    assert all(not c["must_abstain"] for c in cases[:15])
    assert all(c["must_abstain"] and not c["evidence_ids"] and c["expected_answer"] == "档案未提供依据，拒绝回答"
               for c in cases[15:])
    with (out / "dify_rag_eval_20.csv").open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        for key in ("evidence_ids", "forbidden_claims", "must_abstain"):
            row[key] = json.loads(row[key])
    assert rows == cases


def test_offline_readonly_and_loopback_export_match(api, store, monkeypatch):
    seed(store, monkeypatch)
    for i in range(51):
        store.submit(jobs.Submission(title=f"待补 {i}"), "test")
    store.submit(jobs.Submission(title="第二页", text="要求负责工作流设计和验收，熟悉 Python 编程及客户需求调研流程。",
                                 salary="8-10K"), config.profile_version())
    monkeypatch.setattr(config, "API_URL", str(api.base_url))
    monkeypatch.setattr(config, "local_token", lambda: "local-test-token")
    live = asyncio.run(prep.completed_jobs(None))
    assert len(live) == 3 and live[-1]["title"] == "第二页"

    def no_network(*args, **kwargs):
        pytest.fail("offline export must stay in process")

    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr(config, "local_token", no_network)
    assert asyncio.run(prep.completed_jobs(store.path)) == live
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 55


def test_check_leaks_accepts_hr_roles_and_hex_ids():
    for text in ("HR AI产品经理", "已发招呼，等HR查看", "a4ec6b75994f47ddb14124251298cbad"):
        prep.check_leaks({prep.JOBS_MD: text})


def test_check_leaks_stops_before_writing_and_does_not_echo_secrets(tmp_path, monkeypatch, capsys):
    for leak in ("hr@private.invalid", "13987654321", "联系人：王小明", "https://host/path",
                 "二面HR：李某", "HRBP=张小华", "内部ou_private", "密钥sk-private", "王思文（HR）", "招聘经理：张小敏",
                 "李立 HR", "张三 · HR", "ｈｒ＠ｅｘａｍｐｌｅ．ｃｏｍ", "sk-\u200bprivate", "/Users/person/info.md"):
        with pytest.raises(ValueError, match="敏感内容") as exc:
            prep.check_leaks({prep.PROFILE_MD: leak})
        assert leak not in str(exc.value)
        assert public_text(leak) in ("", "内部", "密钥", "二面")
    monkeypatch.setattr(prep, "jobs_markdown", lambda rows: "https://host/private")
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(sys, "argv", ["prepare_dify_eval.py", "--check-leaks"])
    with pytest.raises(SystemExit) as exc:
        prep.main()
    assert exc.value.code != 0 and "host/private" not in capsys.readouterr().err
    assert not (tmp_path / "dify_export").exists()


def test_explicit_missing_database_is_not_created(tmp_path):
    missing = tmp_path / "missing.sqlite3"
    proc = subprocess.run([sys.executable, "scripts/prepare_dify_eval.py", "--db", str(missing),
                           "--out-dir", str(tmp_path)], cwd=config.ROOT, capture_output=True, text=True)
    assert proc.returncode != 0 and not missing.exists() and not list(tmp_path.iterdir())
