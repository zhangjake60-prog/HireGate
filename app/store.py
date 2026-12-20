"""Single-user SQLite store. Open connections only inside the local service."""

from contextlib import contextmanager, closing
import json
from pathlib import Path
import sqlite3
from time import time
from uuid import uuid4

from .evaluations import claim, freeze, record_result
from .jobs import Submission, identify, job_summary

OWNER = "owner"
ENV = "local"
CONFIG = "manual-v1"
CARD_TTL = 24 * 3600


class Store:
    def __init__(self, path: Path, allowed: frozenset[str], initial_budget: int = 0):
        self.path = path
        self.allowed = allowed
        with closing(sqlite3.connect(path)) as db:
            db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
            db.execute("INSERT OR IGNORE INTO budget VALUES (?,?)", (OWNER, initial_budget))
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
                            j.active_evaluation_id AS task_id,j.decision_round,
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

    def get_task(self, task_id):
        with self.transaction() as db:
            row = db.execute("""SELECT e.evaluation_id AS task_id,e.job_id,e.jd_hash,e.profile_version,
                                e.eval_config_version,e.status,e.attempt_no,e.lease_until,e.result,
                                e.evaluation_id IS j.active_evaluation_id AS active
                                FROM evaluations e JOIN jobs j ON j.job_id=e.job_id
                                WHERE e.evaluation_id=? AND e.owner_id=?""", (task_id, OWNER)).fetchone()
            if not row:
                raise LookupError("无此任务")
            task = dict(row)
            task["active"] = bool(task["active"])
            if task["result"]:
                task["result"] = json.loads(task["result"])
            return task

    def submit(self, s: Submission, profile: str) -> dict:
        if s.channel == "feishu" and s.sender_open_id not in self.allowed:
            raise PermissionError
        key, url, digest, complete = identify(s)
        msg = (ENV, s.tenant, s.channel, s.message_id)
        with self.transaction(write=True, timeout=0.5) as db:
            previous = db.execute("""SELECT job_id FROM inbound_messages
                                     WHERE env=? AND tenant=? AND channel=? AND message_id=?""", msg).fetchone()
            if previous:
                return {**self.job(db, previous["job_id"]), "duplicate_message": True, "claimed": False}

            row = db.execute("SELECT * FROM jobs WHERE owner_id=? AND origin_source=? AND job_key=?",
                             (OWNER, s.origin_source, key)).fetchone()
            job_id = row["job_id"] if row else uuid4().hex
            fields = (s.source_job_id, url, s.company, s.title, s.location, s.text, digest,
                      "evaluating" if complete else "pending_content")
            if not row:
                db.execute("""INSERT INTO jobs(job_id,owner_id,origin_source,job_key,source_job_id,url,
                              company,title,location,jd_text,jd_hash,status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                           (job_id, OWNER, s.origin_source, key, *fields))
            elif row["jd_hash"] != digest or (row["status"] == "pending_content") != (not complete):
                freeze(db, job_id)
                db.execute("""UPDATE evaluations SET status='superseded',lease_until=NULL
                              WHERE evaluation_id=? AND status='running'""", (row["active_evaluation_id"],))
                db.execute("""UPDATE jobs SET source_job_id=?,url=?,company=?,title=?,location=?,jd_text=?,
                              jd_hash=?,status=?,active_evaluation_id=NULL WHERE job_id=?""", (*fields, job_id))
            db.execute("INSERT INTO inbound_messages VALUES (?,?,?,?,?,?)", (*msg, job_id, time()))
            lease = None
            if complete:
                lease = claim(db, job_id, profile, CONFIG)
                if lease:
                    # This milestone routes to human review without scoring or paid work.
                    record_result(db, lease, {"mode": "manual_review", "score": None})
                self._open_approval(db, job_id, s.reopen)
                if s.channel == "feishu":
                    db.execute("""INSERT INTO outbox(approval_id,kind,uuid,recipient,status)
                                  SELECT approval_id,'card',?,?,'QUEUED' FROM approvals
                                  WHERE job_id=? AND status='pending' AND expires_at>?
                                  ON CONFLICT(approval_id,kind) DO NOTHING""",
                               (str(uuid4()), s.sender_open_id, job_id, time()))
            return {**self.job(db, job_id), "duplicate_message": False, "claimed": bool(lease)}

    @staticmethod
    def _open_approval(db, job_id, reopen):
        row = db.execute("""SELECT j.status, j.active_evaluation_id FROM jobs j
                            JOIN evaluations e ON j.active_evaluation_id=e.evaluation_id
                            WHERE j.job_id=? AND e.status='completed' AND j.jd_hash=e.jd_hash""",
                         (job_id,)).fetchone()
        if not row or (row["status"] != "evaluating" and not reopen):
            return
        freeze(db, job_id)
        number = db.execute("""UPDATE jobs SET decision_round=decision_round+1,status='pending_approval'
                               WHERE job_id=? RETURNING decision_round""", (job_id,)).fetchone()[0]
        db.execute("""INSERT INTO approvals VALUES (?,?,?,?,'pending',?)""",
                   (uuid4().hex, job_id, row["active_evaluation_id"], number, time() + CARD_TTL))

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
            db.execute("UPDATE jobs SET status=? WHERE job_id=?", (decision, row["job_id"]))
            db.execute("INSERT INTO decision_audit VALUES (?,?,?,?,?)",
                       (approval_id, decision_round, open_id, decision, now))
            db.execute("""INSERT INTO outbox(approval_id,kind,client_token,status)
                          VALUES (?,'write_table',?,'QUEUED')""", (approval_id, str(uuid4())))
            job_row = db.execute(
                "SELECT company,title,location,jd_text FROM jobs WHERE job_id=?", (row["job_id"],)
            ).fetchone()
            summary = job_summary(job_row["company"], job_row["title"], job_row["location"], job_row["jd_text"])
            return {
                "job_id": row["job_id"],
                "decision": decision,
                "decision_round": decision_round,
                "decided_at": now,
                "summary": summary,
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
                                       j.company,j.title,j.location,j.jd_text
                                FROM outbox o JOIN approvals a USING(approval_id)
                                JOIN jobs j ON j.job_id=a.job_id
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
                "summary": job_summary(row["company"], row["title"], row["location"], row["jd_text"]),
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
                                       j.company,j.title,j.location,j.jd_text
                                FROM outbox o
                                JOIN approvals a USING(approval_id)
                                JOIN decision_audit d USING(approval_id)
                                JOIN jobs j ON j.job_id=a.job_id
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
                "summary": job_summary(row["company"], row["title"], row["location"], row["jd_text"]),
            }

    def table_write_receipt(self, key, status, remote_id):
        if status == "SENT" and not remote_id:
            status = "UNKNOWN"
        with self.transaction(write=True) as db:
            return db.execute("""UPDATE outbox SET status=?,remote_id=? WHERE client_token=?
                                 AND kind='write_table' AND status IN ('SENDING','UNKNOWN')""",
                              (status, remote_id, key)).rowcount
