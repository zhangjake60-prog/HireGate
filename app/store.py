"""Single-user SQLite store. Open connections only inside the local service."""

from collections import Counter
from contextlib import contextmanager, closing
import json
from pathlib import Path
import re
import sqlite3
from time import time
import unicodedata
from uuid import uuid4

from . import config, matcher
from .evaluations import Lease, claim, freeze, prepare_evaluation, record_result, reserve, settle
from .jobs import (
    Submission,
    fallback_job_summary,
    identify,
    job_summary,
    normalize,
    redact,
    safe_http_url,
    sanitize_summary,
    trim_summary_lines,
)

OWNER = "owner"
ENV = "local"
CONFIG = "eval.v2"
SUPPORTED_SCHEMAS = ("eval.v1", "eval.v2")
CARD_TTL = 24 * 3600


def migrate(db):
    additions = {
        "jobs": {"salary": "TEXT NOT NULL DEFAULT ''", "application_status": "TEXT NOT NULL DEFAULT ''",
                 "hr_feedback": "TEXT NOT NULL DEFAULT ''"},
        "evaluations": {"eval_status": "TEXT", "track_a_score": "INTEGER", "track_a_decision": "TEXT",
                        "track_b_score": "INTEGER", "track_b_decision": "TEXT",
                        "matched_evidence_ids": "TEXT NOT NULL DEFAULT '[]'", "tech_error_reason": "TEXT"},
    }
    for table, columns in additions.items():
        existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                if name == "application_status":
                    db.execute("UPDATE jobs SET application_status='待投递' WHERE status='approved'")


def reconcile_orphans(db):
    """Finish expired attempts without releasing their unresolved LLM holds."""
    expired = db.execute("""SELECT e.evaluation_id,e.attempt_no,e.job_id FROM evaluations e
                            JOIN step_executions s USING(evaluation_id,attempt_no)
                            WHERE e.status='running' AND e.lease_until<=?
                              AND s.step_key='llm' AND s.status='RESERVED'""", (time(),)).fetchall()
    for eid, attempt, job_id in expired:
        settle(db, Lease(eid, attempt), "llm", None)
        result = matcher.unscored({"score": None, "reject_reasons": [], "suspicious_flags": [], "salary": ""},
                                  "服务中断，扣费状态待核对")
        db.execute("""UPDATE evaluations SET status='completed',lease_until=NULL,result=?,eval_status=?,
                      track_a_score=NULL,track_b_score=NULL,track_a_decision=?,track_b_decision=?,
                      matched_evidence_ids='[]',tech_error_reason=? WHERE evaluation_id=? AND attempt_no=?""",
                   (json.dumps(result, ensure_ascii=False), result["eval_status"], result["track_a_decision"],
                    result["track_b_decision"], result["tech_error_reason"], eid, attempt))
        if db.execute("""SELECT 1 FROM jobs WHERE job_id=? AND active_evaluation_id=?
                         AND status='evaluating'""", (job_id, eid)).fetchone():
            Store._open_approval(db, job_id, eid)


def read_result(payload):
    result = json.loads(payload or "{}")
    # Cached eval.v1 results may still list concept-only evidence or use ID order.
    if "evidence_levels" in result:
        levels = result["evidence_levels"]
        result["matched_evidence_ids"] = matcher.ranked_evidence_ids(
            {key: levels[key] for key in result.get("matched_evidence_ids", []) if key in levels})
    return result


def _public_dimension(dim: dict) -> dict:
    reason = dim.get("short_reason", "")
    gap = dim.get("gap_or_risk", "")
    item: dict = {
        "dim_key": dim["dim_key"],
        "short_reason": sanitize_summary(reason if isinstance(reason, str) else "", 300),
        "gap_or_risk": sanitize_summary(gap if isinstance(gap, str) else "", 300),
    }
    if dim.get("jd_priority") in ("MUST", "PREFERRED", "NOT_MENTIONED"):
        item["jd_priority"] = dim["jd_priority"]
    if dim.get("evidence_status") in ("MATCHED", "PARTIAL_TRANSFERABLE", "EVIDENCE_MISSING", "HARD_GAP"):
        item["evidence_status"] = dim["evidence_status"]
    score = dim.get("dim_score")
    if type(score) is int and 0 <= score <= 100:
        item["dim_score"] = score
    return item


LOCATION_LABEL = re.compile(
    r"(?im)^[ \t*-]*(?:工作地点|办公地点|工作城市|工作地址|办公地址|所在城市|城市|base)[ \t]*[:：][ \t]*([^\n|｜]+)"
)
PAREN_SITE = re.compile(
    rf"[（(]\s*(?:[\u4e00-\u9fff]{{2,3}}省)?(({matcher.CITIES})市?(?:[·\-/\s][\u4e00-\u9fff]{{1,6}}|[\u4e00-\u9fff]{{1,4}}区)?)\s*[）)]",
    re.I,
)


def _extract_location(row) -> str:
    raw_loc = row["location"] if "location" in row.keys() else ""
    if cleaned := public_text(raw_loc, 24):
        return cleaned
    jd_text = row["jd_text"] if "jd_text" in row.keys() else ""
    if not isinstance(jd_text, str) or not jd_text:
        return ""
    if labeled := LOCATION_LABEL.search(jd_text):
        if cleaned := public_text(labeled[1], 24):
            return cleaned
    if site := matcher.SITE.search(matcher.clean(jd_text)):
        if cleaned := public_text(site.group(1), 24):
            return cleaned
    if paren := PAREN_SITE.search(jd_text[:120]):
        if cleaned := public_text(paren.group(1), 24):
            return cleaned
    return ""


def _extract_job_summary(overall: dict, jd_text: str) -> list[str] | str:
    raw = overall.get("job_summary")
    if isinstance(raw, list):
        cleaned_items = [
            text for item in raw
            if isinstance(item, str) and (text := public_text(item, 160))
        ]
        if trimmed := trim_summary_lines(cleaned_items, max_items=3, max_total=160):
            return trimmed
    elif isinstance(raw, str) and raw.strip():
        raw_lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if len(raw_lines) > 1:
            cleaned_lines = [text for line in raw_lines if (text := public_text(line, 160))]
            if trimmed := trim_summary_lines(cleaned_lines, max_items=3, max_total=160):
                return "\n".join(trimmed)
        elif cleaned := public_text(raw, 160):
            return cleaned
    return fallback_job_summary(jd_text, 160, cleaner=public_text)


def decision_view(row) -> dict:
    """Only the compact public fields cross the API/Feishu boundary."""
    jd_text = row["jd_text"] if "jd_text" in row.keys() else ""

    def header_field(key, labels, limit):
        value = row[key]
        if not value:
            field = re.search(rf"(?m)^[ \t*-]*(?:{labels})[ \t]*[:：][ \t]*([^\n|｜]+)", jd_text)
            value = field[1] if field else ""
        return sanitize_summary(value, limit)

    result = read_result(row["result"])
    levels = result.get("evidence_levels", {})
    badges = [f"{key}({levels[key]})" for key in result.get("matched_evidence_ids", []) if key in levels]
    overall = result.get("overall") if isinstance(result.get("overall"), dict) else {}
    risk_line = overall.get("card_risk_line", "")
    raw_fit = overall.get("fit_summary")
    pitch_angles = [
        cleaned
        for angle in as_list(overall.get("pitch_angles"))
        if isinstance(angle, str) and (cleaned := sanitize_summary(angle, 300))
    ]
    dimensions = [
        _public_dimension(dim)
        for dim in as_list(result.get("dimensions"))
        if isinstance(dim, dict) and dim.get("dim_key") in matcher.DIM_KEYS
    ]
    raw_url = row["url"] if "url" in row.keys() else ""
    return {
        "summary": job_summary(row["company"], row["title"], row["location"], jd_text),
        "company": header_field("company", "公司名称|公司|企业名称", 64),
        "title": header_field("title", "岗位名称|职位名称|岗位|职位", 36),
        "location": _extract_location(row),
        "salary": sanitize_summary(result.get("salary") or row["salary"], 24),
        "url": safe_http_url(raw_url),
        "eval_status": result.get("eval_status"),
        "evidence_badges": badges,
        "tech_error_reason": result.get("tech_error_reason"),
        "job_summary": _extract_job_summary(overall, jd_text),
        "fit_summary": public_text(raw_fit, 80) if isinstance(raw_fit, str) else "",
        "card_risk_line": public_text(risk_line, 160) if isinstance(risk_line, str) else "",
        "pitch_angles": pitch_angles,
        "dimensions": dimensions,
        **{f"track_{t}_{k}": result.get(f"track_{t}_{k}") for t in "ab" for k in ("score", "decision")},
    }


# Additional redaction for free text shared with clients and the cloud corpus.
# The original credential patterns use word boundaries, which can miss adjacent Han text.
CONTACT_EXTRA = re.compile(
    r"(?i)(?:[\u4e00-\u9fff]{2,4}|[a-z]{2,24}(?: [a-z]{2,24})?)"
    r"(?:[ \t]*[（(·|｜/—-][ \t]*(?=HR|招聘|猎头|recruiter)|[ \t]+(?=HR(?:BP)?(?:[，,。\s]|$)))"
    r"(?:HR(?:BP)?(?![a-z]|\s*[:：=])[）)]?)?|"
    r"(?<![a-z])HR(?:BP)?(?![a-z])\s*[:：=]\s*[^\n。！？；;，,|｜]*|"
    r"(?:招聘(?:者|人|专员|顾问|经理|官)|人事(?:经理|专员)|对接人|面试官|猎头|recruiter)"
    r"\s*[:：=]?\s*[^\n。！？；;，,|｜]*|"
    r"[\u4e00-\u9fff]{1,4}(?:先生|女士|小姐|老师)|"
    r"(?:联系|对接|咨询|找|^|[\s，,。])[\u4e00-\u9fff]经理(?=\s|[，,。:：]|回复|通知|表示|说|约|$)|"
    r"(?<![A-Za-z0-9])(?:\+?86[- ]?)?1[3-9]\d[- ]?\d{4}[- ]?\d{4}(?![A-Za-z0-9])|"
    r"(?<![a-z])(?:ou|on|oc|cli|app|tbl|bascn|sk|pk|ghp|xoxb|xoxp)[-_][A-Za-z0-9_-]+|"
    r"(?:open_id|client_token)(?:\s*[:：=]?\s*[a-z0-9._-]+)?|"
    r"(?:api[_-]?key|app_secret|password|passwd|token|secret)\s*[:：=]\s*\S+|"
    r"bearer\s+\S+|(?:/Users/|/home/|~/|[a-z]:\\|(?:ftp|file)://)\S+"
)
INVISIBLE = re.compile(r"[\u200b-\u200f\ufeff]")
EVIDENCE_ID = re.compile(r"EV-[0-9]{2}")
TRACK_FIELDS = tuple(f"track_{t}_{k}" for t in "ab" for k in ("score", "decision"))
POSITIVE = ("STRONG_APPLY", "APPLY", "REVIEW")
TRADITIONAL = re.compile("研发|后端|算法|全栈|强化学习")


def public_text(value, limit=300):
    if not isinstance(value, str):
        return ""
    value = INVISIBLE.sub("", value)
    # Preserve the profile's punctuation unless a full-width spelling masks a sensitive value.
    folded = unicodedata.normalize("NFKC", value)
    if folded != value and (redact(folded) != folded or CONTACT_EXTRA.search(folded)):
        value = folded
    cleaned = CONTACT_EXTRA.sub(" ", redact(value))
    return sanitize_summary(cleaned, limit)


def public_evaluation(payload):
    """Treat old, partial and corrupt cached results as unscored. Never copy arbitrary keys."""
    try:
        data = json.loads(payload) if payload else {}
    except (ValueError, TypeError, RecursionError):
        return {}
    if not isinstance(data, dict) or data.get("schema_version") not in SUPPORTED_SCHEMAS:
        return {}
    status = data.get("eval_status")
    if status not in ("SCORED", matcher.TECH_ERROR, matcher.HARD_REJECTED):
        return {}
    ids, levels = data.get("matched_evidence_ids"), data.get("evidence_levels")
    matched = {}
    if status == "SCORED" and isinstance(ids, list) and isinstance(levels, dict):
        matched = {key: levels.get(key) for key in ids if isinstance(key, str) and EVIDENCE_ID.fullmatch(key)}
    ids = matcher.ranked_evidence_ids(matched)
    overall = data.get("overall")
    if not isinstance(overall, dict):
        overall = {}
    fields = {}
    for t in "ab":
        score, decision = data.get(f"track_{t}_score"), data.get(f"track_{t}_decision")
        fields[f"track_{t}_score"] = score if status == "SCORED" and type(score) is int and 0 <= score <= 100 else None
        fields[f"track_{t}_decision"] = decision if decision in (*POSITIVE, "SKIP", "TECH_REVIEW") else None
    return {
        **fields, "eval_status": status, "matched_evidence_ids": ids,
        "evidence_badges": [f"{key}({matched[key]})" for key in ids],
        "card_risk_line": public_text(overall.get("card_risk_line"), 160),
        "salary": public_text(data.get("salary"), 128),
        "pitch_angles": [s for angle in as_list(overall.get("pitch_angles")) if (s := public_text(angle))],
        "dimensions": [d for d in as_list(data.get("dimensions"))
                       if isinstance(d, dict) and d.get("dim_key") in matcher.DIM_KEYS
                       and d.get("evidence_status") in ("MATCHED", "PARTIAL_TRANSFERABLE", "EVIDENCE_MISSING", "HARD_GAP")],
        "guardrail_audit": data.get("guardrail_audit"),
        "reject_reasons": as_list(data.get("reject_reasons")),
    }


def as_list(value):
    return value if isinstance(value, list) else []


def job_card(row, result):
    def header(key, labels):
        value = row[key]
        if not value:
            field = re.search(rf"(?m)^[ \t*-]*(?:{labels})[ \t]*[:：][ \t]*([^\n|｜]+)", row["header"])
            value = field[1] if field else ""
        return public_text(value, 256)

    company = header("company", "公司名称|公司|企业名称")
    title = header("title", "岗位名称|职位名称|岗位|职位")
    location = public_text(row["location"], 256)
    # Build the summary from structured fields. A short JD must never become its own summary.
    return {
        "job_id": row["job_id"], "origin_source": public_text(row["origin_source"], 256) or "unknown",
        "company": company, "title": title, "location": location,
        "salary": result.get("salary") or public_text(row["salary"], 128),
        "status": row["status"], "application_status": public_text(row["application_status"], 256),
        "eval_status": result.get("eval_status"), **{key: result.get(key) for key in TRACK_FIELDS},
        "matched_evidence_ids": result.get("matched_evidence_ids", []),
        "card_risk_line": result.get("card_risk_line", ""),
        "summary": job_summary(company, title, location),
    }


# eval.v1 stores the final cap per track, not the particular clause that triggered it.
CAP_REASONS = {44: "硬性技术门槛", 55: "独立编码或 SQL 性能要求", 60: "业务交付或管理年限", 72: "必需项证据不足"}


def missing_skills(result):
    for dim in result["dimensions"]:
        if dim["evidence_status"] in ("EVIDENCE_MISSING", "HARD_GAP"):
            gap = normalize(public_text(dim.get("gap_or_risk"))).strip(" .。;；,，!?！？").casefold()
            yield dim["dim_key"], gap or dim["evidence_status"]
    audit = result["guardrail_audit"]
    caps = audit.get("caps") if isinstance(audit, dict) else None
    if isinstance(caps, dict):
        for track in ("track_a", "track_b"):
            cap = caps.get(track)
            if type(cap) is int and 0 <= cap < 100:
                yield track, f"封顶 {cap} 分（{CAP_REASONS.get(cap, '原因未记录')}）"


def market_report(rows):
    counts = {k: Counter() for k in ("status", "eval_status", "origin_source", "track_a_decision", "track_b_decision")}
    skills, hits, rejects = Counter(), Counter(), Counter()
    hidden = []
    for row in rows:
        result = public_evaluation(row["result"])
        card = job_card(row, result)
        for key, buckets in counts.items():
            if card[key]:
                buckets[card[key]] += 1
        if card["eval_status"] == matcher.HARD_REJECTED:
            rejects.update({s for reason in result["reject_reasons"] if (s := public_text(reason))})
        if card["eval_status"] != "SCORED":
            continue
        hits.update(card["matched_evidence_ids"])
        skills.update(set(missing_skills(result)))
        if (card["title"] and not TRADITIONAL.search(card["title"])
                and any(card[f"track_{t}_decision"] in POSITIVE for t in "ab")):
            hidden.append({key: card[key] for key in ("job_id", "company", "title", "salary", *TRACK_FIELDS)})

    def ranked(counter):
        return sorted(counter.items(), key=lambda pair: (-pair[1], pair[0]))

    return {
        "totals": {"jobs": counts["status"].total(), **{k: dict(ranked(v)) for k, v in counts.items()}},
        "top_missing_skills": [{"dim_key": key, "gap_or_risk": gap, "count": count}
                               for (key, gap), count in ranked(skills)],
        "evidence_hit_frequency": dict(ranked(hits)), "hidden_ai_roles": hidden,
        "hard_reject_breakdown": dict(ranked(rejects)),
    }


# Join only the active, owner- and revision-matched evaluation. Keep unevaluated jobs visible.
JOB_QUERY = """
    SELECT j.rowid AS position, j.job_id, j.origin_source, j.company, j.title, j.location,
           j.salary, j.status, j.application_status,
           CASE WHEN j.company='' OR j.title='' THEN substr(j.jd_text, 1, 1024) ELSE '' END AS header, e.result
    FROM jobs j LEFT JOIN evaluations e
      ON e.evaluation_id=j.active_evaluation_id AND e.job_id=j.job_id AND e.owner_id=j.owner_id
     AND e.jd_hash=j.jd_hash AND e.status='completed'
     AND CASE WHEN json_valid(e.result) THEN json_extract(e.result, '$.schema_version') IN ('eval.v1','eval.v2')
          AND json_extract(e.result, '$.eval_status')=e.eval_status ELSE 0 END
    WHERE j.owner_id=?
"""


class JobReader:
    """The API's read path also works offline, without migrations, recovery or budget initialization."""

    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def read(self):
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            yield db

    def list_jobs(self, *, status, eval_status, min_score, track, after, limit):
        where = ["j.rowid > ?"]
        args = [OWNER, after]
        if status is not None:
            where.append("j.status=?")
            args.append(status)
        if eval_status is not None:
            where.append("e.eval_status=?")
            args.append(eval_status)
        if min_score is not None or track != "any":
            score_filter = {"a": "e.track_a_score>=?", "b": "e.track_b_score>=?",
                            "any": "(e.track_a_score>=? OR e.track_b_score>=?)"}[track]
            where.extend(["e.eval_status='SCORED'", score_filter])
            args.extend([min_score or 0] * (2 if track == "any" else 1))
        sql = JOB_QUERY + " AND " + " AND ".join(where) + " ORDER BY j.rowid LIMIT ?"
        with self.read() as db:
            rows = db.execute(sql, (*args, limit + 1)).fetchall()
        items = [job_card(row, public_evaluation(row["result"])) for row in rows[:limit]]
        return items, rows[limit - 1]["position"] if len(rows) > limit else None

    def market(self):
        with self.read() as db:
            return market_report(db.execute(JOB_QUERY + " ORDER BY j.rowid", (OWNER,)))

    def job_brief(self, job_id):
        with self.read() as db:
            row = db.execute("""SELECT j.job_id, j.status, j.application_status, j.hr_feedback,
                                e.evaluation_id AS task_id FROM jobs j LEFT JOIN evaluations e
                                ON j.active_evaluation_id=e.evaluation_id AND e.owner_id=j.owner_id
                                 AND e.job_id=j.job_id AND e.jd_hash=j.jd_hash
                                WHERE j.owner_id=? AND j.job_id=?""", (OWNER, job_id)).fetchone()
        if not row:
            raise LookupError
        return {**dict(row), "hr_feedback": public_text(row["hr_feedback"]),
                "application_status": public_text(row["application_status"], 256)}

    def task_brief(self, task_id):
        with self.read() as db:
            row = db.execute("""SELECT j.job_id, e.status, e.result FROM jobs j JOIN evaluations e
                               ON j.active_evaluation_id=e.evaluation_id AND e.owner_id=j.owner_id
                                AND e.job_id=j.job_id AND e.jd_hash=j.jd_hash
                               WHERE j.owner_id=? AND e.evaluation_id=?""", (OWNER, task_id)).fetchone()
        if not row:
            raise LookupError
        result = public_evaluation(row["result"]) if row["status"] == "completed" else {}
        return {"job_id": row["job_id"], "eval_status": result.get("eval_status"),
                **{k: result.get(k) for k in TRACK_FIELDS},
                "evidence_badges": result.get("evidence_badges", []),
                "dimensions": [{key: d[key] for key in ("dim_key", "evidence_status")}
                               for d in result.get("dimensions", [])],
                "card_risk_line": result.get("card_risk_line", ""), "pitch_angles": result.get("pitch_angles", [])}


class Store(JobReader):
    def __init__(self, path: Path, allowed: frozenset[str], initial_budget: int = 0,
                 *, call_limit: int | None = None):
        super().__init__(path)
        self.allowed = allowed
        with closing(sqlite3.connect(path)) as db:
            db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
            db.execute("BEGIN IMMEDIATE")
            migrate(db)
            reconcile_orphans(db)
            db.execute("INSERT OR IGNORE INTO budget VALUES (?,?)", (OWNER, initial_budget))
            if call_limit is not None:
                # One unit per request, including any unresolved reservations across restarts.
                db.execute("""UPDATE budget SET balance=max(0,?-(SELECT coalesce(sum(
                              coalesce(actual_cost,reserved)),0) FROM step_executions WHERE step_key='llm'))
                              WHERE owner_id=?""", (call_limit, OWNER))
            db.commit()

    @contextmanager
    def transaction(self, *, write=False, timeout=2.0):
        with closing(sqlite3.connect(self.path, isolation_level=None, timeout=timeout)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    @staticmethod
    def job(db, job_id):
        row = db.execute("""SELECT j.job_id,j.status,j.origin_source,j.job_key,j.jd_hash,
                            j.active_evaluation_id AS task_id,j.decision_round,j.application_status,j.hr_feedback,
                            a.approval_id,a.expires_at,a.status AS approval_status,
                            (SELECT count(*) FROM evaluations e WHERE e.job_id=j.job_id) AS evaluation_count
                            FROM jobs j LEFT JOIN approvals a ON a.job_id=j.job_id
                              AND a.decision_round=j.decision_round AND a.evaluation_id=j.active_evaluation_id
                            WHERE j.job_id=? AND j.owner_id=?""", (job_id, OWNER)).fetchone()
        if not row:
            raise LookupError("无此岗位")
        return dict(row)

    def get_job(self, job_id):
        with self.transaction() as db:
            return self.job(db, job_id)

    def update_tracking(self, job_id, application_status, hr_feedback):
        with self.transaction(write=True) as db:
            changed = db.execute("""UPDATE jobs SET application_status=coalesce(:progress,application_status),
                                    hr_feedback=coalesce(:feedback,hr_feedback)
                                    WHERE job_id=:job AND owner_id=:owner
                                      AND (application_status<>:progress OR hr_feedback<>:feedback)""",
                                 {"progress": application_status, "feedback": hr_feedback,
                                  "job": job_id, "owner": OWNER}).rowcount
            job = self.job(db, job_id)
            if changed:
                # Target the newest confirmed record only, never rewrite earlier approval rounds.
                db.execute("""INSERT INTO table_sync_queue
                              (client_token,approval_id,record_id,application_status,hr_feedback,status)
                              SELECT ?,a.approval_id,o.remote_id,?,?,'QUEUED'
                              FROM approvals a JOIN outbox o USING(approval_id)
                              WHERE a.job_id=? AND o.kind='write_table' AND o.status='SENT'
                                AND length(trim(o.remote_id))>0
                              ORDER BY a.decision_round DESC LIMIT 1""",
                           (str(uuid4()), job["application_status"], job["hr_feedback"], job_id))
            return job

    def get_task(self, task_id):
        with self.transaction() as db:
            row = db.execute("""SELECT e.evaluation_id AS task_id,e.job_id,e.jd_hash,e.profile_version,
                                e.eval_config_version,e.status,e.attempt_no,e.lease_until,e.result,
                                e.eval_status,e.track_a_score,e.track_a_decision,e.track_b_score,e.track_b_decision,
                                e.matched_evidence_ids,e.tech_error_reason,
                                e.evaluation_id IS j.active_evaluation_id AS active
                                FROM evaluations e JOIN jobs j ON j.job_id=e.job_id
                                WHERE e.evaluation_id=? AND e.owner_id=?""", (task_id, OWNER)).fetchone()
            if not row:
                raise LookupError("无此任务")
            task = dict(row)
            task["active"] = bool(task["active"])
            task["matched_evidence_ids"] = json.loads(task["matched_evidence_ids"])
            if task["result"]:
                task["result"] = read_result(task["result"])
                task["matched_evidence_ids"] = task["result"].get("matched_evidence_ids", task["matched_evidence_ids"])
            return task

    def submit(self, s: Submission, profile: str, *, schedule=None) -> dict:
        if s.channel == "feishu" and s.sender_open_id not in self.allowed:
            raise PermissionError
        key, url, digest, complete = identify(s)
        if complete:
            pre, cfg = prepare_evaluation(s)
            if cfg:
                facts = config.load_profile()
                if facts["profile_version"] != profile:
                    raise ValueError("档案版本已变化，请重新提交")
        msg = (ENV, s.tenant, s.channel, s.message_id)
        with self.transaction(write=True, timeout=0.5) as db:
            previous = db.execute("""SELECT job_id FROM inbound_messages
                                     WHERE env=? AND tenant=? AND channel=? AND message_id=?""", msg).fetchone()
            if previous:
                return {**self.job(db, previous["job_id"]), "duplicate_message": True, "claimed": False}

            row = db.execute("SELECT * FROM jobs WHERE owner_id=? AND origin_source=? AND job_key=?",
                             (OWNER, s.origin_source, key)).fetchone()
            job_id = row["job_id"] if row else uuid4().hex
            fields = (s.source_job_id, url, s.company, s.title, s.location, s.salary, s.text, digest,
                      "evaluating" if complete else "pending_content")
            if not row:
                db.execute("""INSERT INTO jobs(job_id,owner_id,origin_source,job_key,source_job_id,url,
                              company,title,location,salary,jd_text,jd_hash,status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                           (job_id, OWNER, s.origin_source, key, *fields))
            elif row["jd_hash"] != digest or (row["status"] == "pending_content") != (not complete):
                freeze(db, job_id)
                db.execute("""UPDATE evaluations SET status='superseded',lease_until=NULL
                              WHERE evaluation_id=? AND status='running'""", (row["active_evaluation_id"],))
                db.execute("""UPDATE jobs SET source_job_id=?,url=?,company=?,title=?,location=?,salary=?,jd_text=?,
                              jd_hash=?,status=?,active_evaluation_id=NULL WHERE job_id=?""", (*fields, job_id))
            db.execute("INSERT INTO inbound_messages VALUES (?,?,?,?,?,?)", (*msg, job_id, time()))
            if not complete:
                return {**self.job(db, job_id), "duplicate_message": False, "claimed": False}
            lease = claim(db, job_id, profile, CONFIG, int(cfg.timeout_seconds) + 60 if cfg else 60,
                          retry_unpaid=bool(cfg))
            if not (lease and cfg and reserve(db, lease, "llm", 1)):
                if lease:
                    result = matcher.unscored(pre, "模型调用预算不足") if cfg else pre
                    record_result(db, lease, result)
                self._publish(db, job_id, s)
                return {**self.job(db, job_id), "duplicate_message": False, "claimed": bool(lease)}
            job = self.job(db, job_id)

        # Commit both the claim and the budget hold before making any network request.
        def finish():
            result, cost = matcher.evaluate_live(s, pre, facts, cfg)
            with self.transaction(write=True) as db:
                settle(db, lease, "llm", cost)
                if record_result(db, lease, result):
                    self._publish(db, job_id, s)
                return self.job(db, job_id)

        if schedule:
            schedule(finish)
        else:
            job = finish()
        return {**job, "duplicate_message": False, "claimed": True, "llm_calls": 1}

    def _publish(self, db, job_id, s):
        row = db.execute("""SELECT j.status,j.active_evaluation_id,e.eval_status,e.track_a_decision,e.track_b_decision
                            FROM jobs j JOIN evaluations e ON j.active_evaluation_id=e.evaluation_id
                            WHERE j.job_id=? AND e.status='completed' AND j.jd_hash=e.jd_hash""",
                         (job_id,)).fetchone()
        if not row:
            return
        recipient = s.sender_open_id if s.channel == "feishu" else None
        if s.channel == "n8n":
            decisions = ("STRONG_APPLY", "APPLY", "REVIEW")
            needs_review = (row["eval_status"] == matcher.TECH_ERROR or row["track_a_decision"] in decisions
                            or row["track_b_decision"] in decisions)
            if row["eval_status"] == matcher.HARD_REJECTED or not needs_review:
                db.execute("UPDATE jobs SET status='rejected' WHERE job_id=? AND status='evaluating'", (job_id,))
                return
            recipient = sorted(self.allowed)[0] if self.allowed else None

        # A silent n8n skip has no human decision and can still be reviewed directly.
        skipped = row["status"] == "rejected" and not self.job(db, job_id)["approval_id"]
        if row["status"] == "evaluating" or s.reopen or skipped:
            self._open_approval(db, job_id, row["active_evaluation_id"])
        if recipient:
            db.execute("""INSERT INTO outbox(approval_id,kind,uuid,recipient,status)
                          SELECT approval_id,'card',?,?,'QUEUED' FROM approvals
                          WHERE job_id=? AND status='pending' AND expires_at>?
                          ON CONFLICT(approval_id,kind) DO NOTHING""",
                       (str(uuid4()), recipient, job_id, time()))

    @staticmethod
    def _open_approval(db, job_id, evaluation_id):
        freeze(db, job_id)
        number = db.execute("""UPDATE jobs SET decision_round=decision_round+1,status='pending_approval'
                               WHERE job_id=? RETURNING decision_round""", (job_id,)).fetchone()[0]
        db.execute("""INSERT INTO approvals VALUES (?,?,?,?,'pending',?)""",
                   (uuid4().hex, job_id, evaluation_id, number, time() + CARD_TTL))

    def decide(self, approval_id, decision_round, open_id, decision):
        if not open_id or open_id not in self.allowed:
            raise PermissionError
        with self.transaction(write=True, timeout=0.4) as db:
            now = time()
            row = db.execute("""UPDATE approvals SET status=?
                                WHERE approval_id=? AND decision_round=? AND status='pending' AND expires_at>?
                                AND EXISTS (SELECT 1 FROM jobs j WHERE j.job_id=approvals.job_id AND j.owner_id=?
                                    AND j.decision_round=approvals.decision_round AND j.status='pending_approval'
                                    AND j.active_evaluation_id=approvals.evaluation_id)
                                RETURNING job_id""", (decision, approval_id, decision_round, now, OWNER)).fetchone()
            if not row:
                return None
            db.execute("""UPDATE jobs SET status=?,application_status=CASE
                          WHEN application_status IN ('', '待投递') THEN ? ELSE application_status END
                          WHERE job_id=?""", (decision, "待投递" if decision == "approved" else "", row["job_id"]))
            db.execute("INSERT INTO decision_audit VALUES (?,?,?,?,?)",
                       (approval_id, decision_round, open_id, decision, now))
            db.execute("""INSERT INTO outbox(approval_id,kind,client_token,status)
                          VALUES (?,'write_table',?,'QUEUED')""", (approval_id, str(uuid4())))
            job_row = db.execute(
                "SELECT company,title,location,url,jd_text FROM jobs WHERE job_id=?", (row["job_id"],)
            ).fetchone()
            summary = job_summary(job_row["company"], job_row["title"], job_row["location"], job_row["jd_text"])
            return {
                "job_id": row["job_id"],
                "decision": decision,
                "decision_round": decision_round,
                "decided_at": now,
                "summary": summary,
                "url": safe_http_url(job_row["url"]),
            }

    def take_card(self):
        with self.transaction(write=True) as db:
            now = time()
            # A lost worker may already have sent the card. Never replay it blindly.
            db.execute("""UPDATE outbox SET status='UNKNOWN' WHERE kind='card'
                          AND status='SENDING' AND started_at<?""", (now - 60,))
            db.execute("""UPDATE outbox SET status='CANCELLED' WHERE kind='card' AND status='QUEUED'
                          AND approval_id IN (SELECT approval_id FROM approvals
                                              WHERE status!='pending' OR expires_at<=?)""", (now,))
            row = db.execute("""SELECT o.uuid,o.recipient,a.approval_id,a.job_id,a.decision_round,
                                       j.company,j.title,j.location,j.salary,j.url,j.jd_text,e.result
                                FROM outbox o JOIN approvals a USING(approval_id)
                                JOIN jobs j ON j.job_id=a.job_id
                                JOIN evaluations e ON e.evaluation_id=a.evaluation_id
                                WHERE o.kind='card' AND o.status='QUEUED' ORDER BY o.rowid LIMIT 1""").fetchone()
            if not row:
                return None
            if row["recipient"] not in self.allowed:
                db.execute("UPDATE outbox SET status='CANCELLED' WHERE uuid=?", (row["uuid"],))
                return None
            db.execute("UPDATE outbox SET status='SENDING',started_at=? WHERE uuid=?", (now, row["uuid"]))
            return {
                "uuid": row["uuid"],
                "recipient": row["recipient"],
                "approval_id": row["approval_id"],
                "job_id": row["job_id"],
                "decision_round": row["decision_round"],
                **decision_view(row),
            }

    def card_receipt(self, key, status, remote_id):
        if status == "SENT" and not remote_id:
            status = "UNKNOWN"
        with self.transaction(write=True) as db:
            return db.execute("""UPDATE outbox SET status=?,remote_id=? WHERE uuid=?
                                 AND kind='card' AND status IN ('SENDING','UNKNOWN')""", (status, remote_id, key)).rowcount

    def take_table_write(self):
        with self.transaction(write=True) as db:
            now = time()
            # A lost worker may already have created the Bitable record. Never replay blindly.
            db.execute("""UPDATE outbox SET status='UNKNOWN' WHERE kind='write_table'
                          AND status='SENDING' AND started_at<?""", (now - 60,))
            row = db.execute("""SELECT o.client_token,a.approval_id,a.job_id,a.decision_round,
                                       d.decision,d.decided_at,
                                       j.company,j.title,j.location,j.salary,j.jd_text,e.result,
                                       j.application_status,j.hr_feedback
                                FROM outbox o
                                JOIN approvals a USING(approval_id)
                                JOIN decision_audit d USING(approval_id)
                                JOIN jobs j ON j.job_id=a.job_id
                                JOIN evaluations e ON e.evaluation_id=a.evaluation_id
                                WHERE o.kind='write_table' AND o.status='QUEUED'
                                ORDER BY o.rowid LIMIT 1""").fetchone()
            if not row:
                return None
            db.execute("UPDATE outbox SET status='SENDING',started_at=? WHERE client_token=?",
                       (now, row["client_token"]))
            return {
                "client_token": row["client_token"],
                "approval_id": row["approval_id"],
                "job_id": row["job_id"],
                "decision_round": row["decision_round"],
                "decision": row["decision"],
                "decided_at": row["decided_at"],
                "application_status": row["application_status"],
                "hr_feedback": row["hr_feedback"],
                **decision_view(row),
            }

    def table_write_receipt(self, key, status, remote_id):
        if status == "SENT" and not remote_id:
            status = "UNKNOWN"
        with self.transaction(write=True) as db:
            return db.execute("""UPDATE outbox SET status=?,remote_id=? WHERE client_token=?
                                 AND kind='write_table' AND status IN ('SENDING','UNKNOWN')""",
                              (status, remote_id, key)).rowcount

    def take_table_update(self):
        with self.transaction(write=True) as db:
            now = time()
            db.execute("""UPDATE table_sync_queue SET status='UNKNOWN'
                          WHERE status='SENDING' AND started_at<?""", (now - 60,))
            # Serialize edits to a single remote row, including unresolved lease expirations.
            row = db.execute("""UPDATE table_sync_queue SET status='SENDING',started_at=?
                                WHERE rowid=(
                                    SELECT q.rowid FROM table_sync_queue q WHERE q.status='QUEUED'
                                    AND NOT EXISTS (SELECT 1 FROM table_sync_queue older
                                                    WHERE older.record_id=q.record_id
                                                      AND older.status IN ('SENDING','UNKNOWN'))
                                    ORDER BY q.rowid LIMIT 1)
                                RETURNING client_token,approval_id,record_id,application_status,hr_feedback""",
                             (now,)).fetchone()
            return dict(row) if row else None

    def table_update_receipt(self, key, status, remote_id):
        with self.transaction(write=True) as db:
            return db.execute("""UPDATE table_sync_queue SET status=CASE
                                 WHEN :status='SENT' AND record_id IS NOT :remote THEN 'UNKNOWN'
                                 ELSE :status END
                                 WHERE client_token=:key AND status IN ('SENDING','UNKNOWN')""",
                              {"key": key, "status": status, "remote": remote_id}).rowcount
