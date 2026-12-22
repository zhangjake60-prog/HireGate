"""Prepare work outside SQLite. Claim, reserve and settle in short write transactions."""

from dataclasses import dataclass
import json
import sqlite3
from time import time
from uuid import uuid4

from . import config, matcher
from .jobs import Submission


def prepare_evaluation(job: Submission) -> tuple[dict, config.LLMConfig | None]:
    pre = matcher.run_pre_filter(job.text, title=job.title, salary=job.salary, location=job.location)
    if pre["eval_status"] == matcher.HARD_REJECTED:
        return matcher.unscored(pre), None
    try:
        cfg = config.llm_config()
    except ValueError:
        return matcher.unscored(pre, "模型配置无效，请检查地址、模型、超时和温度"), None
    if not cfg.api_key:
        return matcher.unscored(pre, "未配置 LLM_API_KEY"), None
    return pre, cfg


@dataclass(frozen=True)
class Lease:
    evaluation_id: str
    attempt_no: int


def freeze(db: sqlite3.Connection, job_id: str) -> None:
    db.execute("UPDATE approvals SET status='frozen' WHERE job_id=? AND status='pending'", (job_id,))
    db.execute("""UPDATE outbox SET status='CANCELLED' WHERE kind='card' AND status='QUEUED'
                  AND approval_id IN (SELECT approval_id FROM approvals WHERE job_id=?)""", (job_id,))


def claim(db: sqlite3.Connection, job_id: str, profile: str, config: str,
          lease_seconds: int = 60, retry_unpaid: bool = False) -> Lease | None:
    """Select the requested version and claim only a new or expired attempt."""
    job = db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if not job or job["status"] == "pending_content":
        return None
    key = (job["owner_id"], job_id, job["jd_hash"], profile, config)
    old = db.execute("""SELECT * FROM evaluations WHERE owner_id=? AND job_id=?
                        AND jd_hash=? AND profile_version=? AND eval_config_version=?""", key).fetchone()
    now = time()
    eid = old["evaluation_id"] if old else uuid4().hex
    if old and old["status"] == "running" and old["lease_until"] > now:
        return None
    if old and old["status"] != "completed" and db.execute("""SELECT 1 FROM step_executions WHERE evaluation_id=?
                             AND status IN ('UNKNOWN','RESERVED')""", (eid,)).fetchone():
        return None  # Unresolved charges must never be retried on lease expiry.

    # A new submission can recover a configuration/budget error, never a paid attempt.
    retry = (old is not None and retry_unpaid and old["eval_status"] == matcher.TECH_ERROR
             and db.execute("""SELECT 1 FROM budget WHERE owner_id=? AND balance>0 AND NOT EXISTS
                                (SELECT 1 FROM step_executions WHERE evaluation_id=? AND step_key='llm')""",
                            (job["owner_id"], eid)).fetchone() is not None)
    if not old:
        db.execute("""INSERT INTO evaluations(evaluation_id,owner_id,job_id,jd_hash,profile_version,
                      eval_config_version,status,lease_until,attempt_no)
                      VALUES (?,?,?,?,?,?,'running',?,1)""", (eid, *key, now + lease_seconds))
    elif old["status"] != "completed" or retry:
        db.execute("""UPDATE evaluations SET status='running',lease_until=?,attempt_no=attempt_no+1,
                      result=NULL,eval_status=NULL,tech_error_reason=NULL,track_a_decision=NULL,track_b_decision=NULL
                      WHERE evaluation_id=?""", (now + lease_seconds, eid))

    if job["active_evaluation_id"] != eid or retry:
        freeze(db, job_id)
        db.execute("""UPDATE evaluations SET status='superseded',lease_until=NULL
                      WHERE evaluation_id=? AND evaluation_id!=? AND status='running'""",
                   (job["active_evaluation_id"], eid))
        db.execute("UPDATE jobs SET status='evaluating',active_evaluation_id=? WHERE job_id=?",
                   (eid, job_id))
    if old and old["status"] == "completed" and not retry:
        return None  # A -> B -> A can reuse the result, never the old approval.
    return Lease(eid, old["attempt_no"] + 1 if old else 1)


def record_result(db: sqlite3.Connection, lease: Lease, result: dict) -> bool:
    """Account for a late reply without ever publishing it as the active result."""
    payload = json.dumps(result, ensure_ascii=False)
    current = db.execute("""UPDATE evaluations SET status='completed',result=?,lease_until=NULL,
                            eval_status=?,track_a_score=?,track_a_decision=?,track_b_score=?,track_b_decision=?,
                            matched_evidence_ids=?,tech_error_reason=?
                            WHERE evaluation_id=? AND attempt_no=? AND status='running' AND lease_until>?
                            AND EXISTS (SELECT 1 FROM jobs j WHERE j.active_evaluation_id=evaluations.evaluation_id
                                        AND j.jd_hash=evaluations.jd_hash)""",
                         (payload, result.get("eval_status"), result.get("track_a_score"),
                          result.get("track_a_decision"), result.get("track_b_score"),
                          result.get("track_b_decision"), json.dumps(result.get("matched_evidence_ids", [])),
                          result.get("tech_error_reason"), lease.evaluation_id, lease.attempt_no, time())).rowcount
    db.execute("""INSERT INTO step_executions(evaluation_id,attempt_no,step_key,status,result)
                  VALUES (?,?,'result',?,?) ON CONFLICT DO NOTHING""",
               (lease.evaluation_id, lease.attempt_no, "SETTLED" if current else "LATE", payload))
    return bool(current)


def reserve(db: sqlite3.Connection, lease: Lease, step_key: str, worst_cost: int) -> bool:
    """Reserve integer units before an external step. No network I/O in this transaction."""
    if type(worst_cost) is not int or worst_cost <= 0 or step_key == "result":
        raise ValueError("无效预留")
    eid = lease.evaluation_id
    taken = db.execute("""UPDATE budget SET balance=balance-? WHERE balance>=?
                          AND owner_id IN (SELECT owner_id FROM evaluations WHERE evaluation_id=?
                              AND attempt_no=? AND status='running' AND lease_until>?)
                          AND NOT EXISTS (SELECT 1 FROM step_executions WHERE evaluation_id=? AND step_key=?)""",
                       (worst_cost, worst_cost, eid, lease.attempt_no, time(), eid, step_key)).rowcount
    if taken:
        db.execute("""INSERT INTO step_executions(evaluation_id,attempt_no,step_key,status,reserved)
                      VALUES (?,?,?,'RESERVED',?)""", (eid, lease.attempt_no, step_key, worst_cost))
    return bool(taken)


def settle(db: sqlite3.Connection, lease: Lease, step_key: str, actual_cost: int | None,
           workflow_run_id: str | None = None) -> bool:
    """Unknown cost keeps the full hold. Only a confirmed cost releases the difference."""
    if actual_cost is not None and (type(actual_cost) is not int or actual_cost < 0):
        raise ValueError("费用须为非负整数")
    row = db.execute("""UPDATE step_executions SET status=?,actual_cost=?,
                        workflow_run_id=coalesce(?, workflow_run_id)
                        WHERE evaluation_id=? AND attempt_no=? AND step_key=?
                        AND status IN ('RESERVED','UNKNOWN') RETURNING reserved""",
                     ("UNKNOWN" if actual_cost is None else "SETTLED", actual_cost, workflow_run_id,
                      lease.evaluation_id, lease.attempt_no, step_key)).fetchone()
    if row and actual_cost is not None:
        db.execute("""UPDATE budget SET balance=balance+? WHERE owner_id=(
                      SELECT owner_id FROM evaluations WHERE evaluation_id=?)""",
                   (row["reserved"] - actual_cost, lease.evaluation_id))
    return row is not None
