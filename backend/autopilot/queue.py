"""Durable queues stored beside the business data: leases, fencing, retry, dead-letter."""
import random

from .db import audit

BACKOFF_BASE = 30
BACKOFF_MAX = 3600


class LeaseLost(Exception):
    """Another worker or a control action took over this job; discard our result."""


def enqueue(conn, *, tenant_id, campaign_id, queue, now, lead_id=None, step=0, run_at=None, key=None):
    """Idempotent. Call inside the same transaction as the state change that causes it."""
    key = key or f"{queue}:{lead_id or campaign_id}:{step}"
    conn.execute(
        "INSERT INTO jobs(tenant_id,campaign_id,queue,lead_id,step,run_at,dedupe_key,created_at) "
        "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(dedupe_key) DO NOTHING",
        (tenant_id, campaign_id, queue, lead_id, step, run_at or now, key, now))


def claim(db, queue, worker_id, now, lease_seconds):
    """Claim one due job of a RUNNING campaign. Paused/stopped campaigns are never claimed."""
    with db.tx() as c:
        row = c.execute(
            "SELECT j.id FROM jobs j JOIN campaigns k ON k.id=j.campaign_id "
            "WHERE j.queue=? AND j.status='queued' AND j.run_at<=? AND k.state='RUNNING' "
            "ORDER BY j.run_at, j.id LIMIT 1", (queue, now)).fetchone()
        if not row:
            return None
        c.execute("UPDATE jobs SET status='leased', lease_owner=?, lease_until=?, attempts=attempts+1 "
                  "WHERE id=?", (worker_id, now + lease_seconds, row["id"]))
        return dict(c.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())


def assert_leased(conn, job):
    row = conn.execute("SELECT status, lease_owner, attempts FROM jobs WHERE id=?", (job["id"],)).fetchone()
    if not row or row["status"] != "leased" or row["lease_owner"] != job["lease_owner"] \
            or row["attempts"] != job["attempts"]:
        raise LeaseLost(job["id"])


def complete(conn, job, status="done"):
    conn.execute("UPDATE jobs SET status=?, lease_owner=NULL, lease_until=NULL, last_error=NULL WHERE id=?",
                 (status, job["id"]))


def defer(db, job, run_at, reason):
    """Not a failure (rate limit, window, cap): does not consume a retry attempt."""
    with db.tx() as c:
        assert_leased(c, job)
        c.execute("UPDATE jobs SET status='queued', run_at=?, attempts=attempts-1, lease_owner=NULL, "
                  "lease_until=NULL, last_error=? WHERE id=?", (run_at, reason, job["id"]))


def fail(db, job, error: str, now, max_attempts, retry_after=None):
    with db.tx() as c:
        assert_leased(c, job)
        if job["attempts"] >= max_attempts:
            _dead_letter(c, job, error, now)
            return "dead"
        delay = retry_after or min(BACKOFF_MAX, BACKOFF_BASE * 2 ** (job["attempts"] - 1))
        delay *= 1 + random.random() * 0.2
        c.execute("UPDATE jobs SET status='queued', run_at=?, lease_owner=NULL, lease_until=NULL, "
                  "last_error=? WHERE id=?", (now + delay, error[:300], job["id"]))
        return "queued"


def recover_expired(db, now, max_attempts) -> int:
    """Return jobs of crashed workers to their queues; poison jobs go to dead-letter."""
    with db.tx() as c:
        rows = c.execute("SELECT * FROM jobs WHERE status='leased' AND lease_until<?", (now,)).fetchall()
        for job in rows:
            if job["attempts"] >= max_attempts:
                _dead_letter(c, job, "lease expired repeatedly", now)
            else:
                c.execute("UPDATE jobs SET status='queued', lease_owner=NULL, lease_until=NULL, "
                          "last_error='lease expired' WHERE id=?", (job["id"],))
        return len(rows)


def _dead_letter(c, job, error, now):
    c.execute("UPDATE jobs SET status='dead', lease_owner=NULL, lease_until=NULL, last_error=? WHERE id=?",
              (error[:300], job["id"]))
    audit(c, job["tenant_id"], "job.dead_lettered", campaign_id=job["campaign_id"],
          lead_id=job["lead_id"], detail=f"{job['queue']}: {error[:200]}", at=now)


def cancel_for_lead(conn, lead_id):
    conn.execute("UPDATE jobs SET status='cancelled', lease_owner=NULL, lease_until=NULL "
                 "WHERE lead_id=? AND status IN ('queued','leased')", (lead_id,))


def cancel_for_campaign(conn, campaign_id):
    conn.execute("UPDATE jobs SET status='cancelled', lease_owner=NULL, lease_until=NULL "
                 "WHERE campaign_id=? AND status IN ('queued','leased')", (campaign_id,))
