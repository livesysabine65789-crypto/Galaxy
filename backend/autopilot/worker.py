"""Worker loop and scheduler. Run any number of these processes against one database."""
import json
import logging
import os
import socket
import threading
import uuid

from . import pipeline, queue as q
from .db import audit
from .domain import CampaignConfig, QUEUES
from .providers import ProviderError

log = logging.getLogger("autopilot.worker")


def event(name, **fields):
    """Structured log line. Only identifiers and error classes: never addresses or content."""
    log.info(json.dumps({"event": name, **fields}))


def run_one(ctx, queue, worker_id) -> bool:
    s = ctx.settings
    job = q.claim(ctx.db, queue, worker_id, ctx.clock(), s.lease_seconds)
    if not job:
        return False
    try:
        try:
            pipeline.HANDLERS[queue](ctx, job)
        except pipeline.Defer as d:
            q.defer(ctx.db, job, d.until, d.reason)
        except q.LeaseLost:
            raise
        except ProviderError as e:
            status = q.fail(ctx.db, job, str(e), ctx.clock(), s.max_attempts, e.retry_after)
            event("job.retry", queue=queue, job=job["id"], status=status, error=str(e))
        except Exception as e:  # programming or data error: retry, then dead-letter
            status = q.fail(ctx.db, job, type(e).__name__, ctx.clock(), s.max_attempts)
            event("job.error", queue=queue, job=job["id"], status=status, error=type(e).__name__)
    except q.LeaseLost:
        event("job.lease_lost", queue=queue, job=job["id"])
    return True


def tick(ctx):
    """Recurring duties: lease recovery, recurring discovery, completion, retention."""
    now, s, db = ctx.clock(), ctx.settings, ctx.db
    q.recover_expired(db, now, s.max_attempts)
    for camp in db.all("SELECT * FROM campaigns WHERE state='RUNNING'"):
        cfg = CampaignConfig.model_validate_json(camp["config"])
        with db.tx() as c:
            if c.execute("SELECT state FROM campaigns WHERE id=?", (camp["id"],)).fetchone()[0] != "RUNNING":
                continue
            done = pipeline.contacted_count(c, camp["id"]) >= cfg.target_count
            busy = c.execute(
                "SELECT COUNT(*) FROM jobs WHERE campaign_id=? AND status IN ('queued','leased') "
                "AND queue<>'discover' AND NOT (queue='send' AND step=0)", (camp["id"],)).fetchone()[0]
            review = c.execute(
                "SELECT COUNT(*) FROM drafts d JOIN leads l ON l.id=d.lead_id WHERE l.campaign_id=? "
                "AND d.status='awaiting_review' AND l.state='CONTACTED'", (camp["id"],)).fetchone()[0]
            if done and not busy and not review:
                c.execute("UPDATE campaigns SET state='COMPLETED', updated_at=? WHERE id=?", (now, camp["id"]))
                q.cancel_for_campaign(c, camp["id"])
                audit(c, camp["tenant_id"], "campaign.completed", campaign_id=camp["id"], at=now)
            elif not done and camp["next_discovery_at"] <= now:
                q.enqueue(c, tenant_id=camp["tenant_id"], campaign_id=camp["id"], queue="discover",
                          now=now, key=f"discover:{camp['id']}:{int(now)}")
                c.execute("UPDATE campaigns SET next_discovery_at=? WHERE id=?",
                          (now + cfg.discovery_interval_minutes * 60, camp["id"]))
    purge(ctx)


def purge(ctx):
    """Delete personal data of finished campaigns after the retention period. Suppressions stay."""
    cutoff = ctx.clock() - ctx.settings.retention_days * 86400
    with ctx.db.tx() as c:
        old = "SELECT id FROM campaigns WHERE state IN ('STOPPED','COMPLETED') AND updated_at<?"
        c.execute(f"DELETE FROM leads WHERE campaign_id IN ({old})", (cutoff,))
        c.execute(f"DELETE FROM import_rows WHERE campaign_id IN ({old})", (cutoff,))
        c.execute("DELETE FROM test_outbox WHERE at<?", (cutoff,))
        c.execute("DELETE FROM login_failures WHERE at<?", (ctx.clock() - 900,))
        c.execute("DELETE FROM sessions WHERE expires_at<?", (ctx.clock(),))
        c.execute("DELETE FROM rate_windows WHERE window<?", (int(ctx.clock() // 60) - 10,))


def run(ctx, stop: threading.Event, threads=None, idle=0.5):
    base = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"

    def loop(n):
        worker_id = f"{base}-{n}"
        while not stop.is_set():
            worked = False
            # Stagger starting queues so a busy early stage cannot starve sending.
            for i in range(len(QUEUES)):
                if stop.is_set():
                    break
                try:
                    worked |= run_one(ctx, QUEUES[(i + n) % len(QUEUES)], worker_id)
                except Exception as e:
                    event("worker.error", error=type(e).__name__)
                    stop.wait(2)
            if not worked:
                stop.wait(idle)

    pool = [threading.Thread(target=loop, args=(n,), daemon=True) for n in range(threads or ctx.settings.workers)]
    for t in pool:
        t.start()
    event("worker.started", threads=len(pool))
    while not stop.is_set():
        try:
            tick(ctx)
            with ctx.db.tx() as c:
                c.execute("INSERT OR REPLACE INTO worker_heartbeats VALUES (?,?)", (base, ctx.clock()))
                c.execute("DELETE FROM worker_heartbeats WHERE at<?", (ctx.clock() - 3600,))
        except Exception as e:
            event("scheduler.error", error=type(e).__name__)
        stop.wait(1)
    for t in pool:
        t.join(timeout=60)
