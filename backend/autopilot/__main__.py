"""CLI: python -m autopilot {serve|worker|dev|migrate|seed-demo|backup FILE}"""
import logging
import os
import signal
import sqlite3
import sys
import threading

from . import providers, worker
from .api import create_app, hash_password
from .config import ConfigError, Settings
from .db import Database, new_id
from .domain import CampaignConfig
from .pipeline import Ctx


def seed_demo(ctx):
    """Creates a clearly-labelled demo account and draft campaign. Test mode only."""
    if ctx.settings.mode != "test":
        sys.exit("seed-demo refuses to run outside test mode")
    password = os.environ.get("DEMO_PASSWORD", "")
    if len(password) < 12:
        sys.exit("set DEMO_PASSWORD (12+ characters)")
    cfg = CampaignConfig(
        name="[DEMO] Operations outreach", objective="Book a short intro call",
        audience="Operations leads at small software firms", target_count=5, sources=["demo"],
        sender_name="Demo Sender", sender_email="sender@autopilot-demo.test",
        postal_address="1 Demo Street, Test City (synthetic)", weekdays=[0, 1, 2, 3, 4, 5, 6],
        window_start_hour=0, window_end_hour=24, per_domain_daily_cap=3,
        steps=[{"subject": "Quick question for {company}",
                "body": "Hi {first_name},\n\n{opening_line}\n\nWould a short call be useful?\n\n{sender_name}"},
               {"subject": "Following up, {first_name}",
                "body": "Hi {first_name},\n\nChecking whether my last note reached you.\n\n{sender_name}",
                "delay_days": 3}])
    with ctx.db.tx() as c:
        if c.execute("SELECT 1 FROM users").fetchone():
            sys.exit("database already has users; use a fresh AUTOPILOT_DB_PATH for demo data")
        tenant, user, now = new_id(), new_id(), ctx.clock()
        c.execute("INSERT INTO tenants VALUES (?,?,?)", (tenant, "DEMO", now))
        c.execute("INSERT INTO users VALUES (?,?,?,?,?)",
                  (user, tenant, "demo@autopilot-demo.test", hash_password(password), now))
        c.execute("INSERT INTO campaigns(id,tenant_id,name,config,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                  (new_id(), tenant, cfg.name, cfg.model_dump_json(), now, now))
    print("Seeded demo@autopilot-demo.test")


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "dev"
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        settings = Settings.from_env()
    except ConfigError as e:
        sys.exit(f"Configuration error: {e}")
    os.umask(0o077)
    db = Database(settings.db_path)
    applied = db.migrate()
    ctx = Ctx(db, settings, providers.build(settings, db))
    if command == "migrate":
        print("applied:", applied or "nothing")
    elif command == "seed-demo":
        seed_demo(ctx)
    elif command == "backup":
        if len(sys.argv) != 3:
            sys.exit("usage: backup FILE")
        with sqlite3.connect(sys.argv[2]) as target:
            db.conn.backup(target)
        print("backup written")
    elif command in ("serve", "worker", "dev"):
        stop = threading.Event()
        if command == "worker":
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stop.set())
            worker.run(ctx, stop)
            return
        thread = None
        if command == "dev":
            thread = threading.Thread(target=worker.run, args=(ctx, stop))
            thread.start()
        import uvicorn
        # access_log off: unsubscribe tokens appear in URL paths.
        uvicorn.run(create_app(ctx), host=os.environ.get("HOST", "127.0.0.1"),
                    port=int(os.environ.get("PORT", "8080")), access_log=False)
        stop.set()
        if thread:
            thread.join()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
