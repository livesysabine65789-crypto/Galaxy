"""Stage handlers. Each does provider I/O outside any transaction, then applies the
outcome, enqueues the next stage and completes its job in ONE fenced transaction."""
import hmac
import json
import time
from datetime import datetime, timedelta
from hashlib import sha256 as _sha
from zoneinfo import ZoneInfo

from . import queue as q
from .db import audit, new_id
from .domain import (CampaignConfig, OPTED_OUT, TERMINAL, can_transition, normalize_domain,
                     normalize_email, person_key, sha256)
from .providers import AmbiguousSend, Mail, ProviderError, Rejected


class Defer(Exception):
    def __init__(self, until, reason):
        self.until, self.reason = until, reason


class Ctx:
    def __init__(self, db, settings, providers, clock=time.time):
        self.db, self.settings, self.providers, self.clock = db, settings, providers, clock

    def unsubscribe_token(self, send_id):
        sig = hmac.new(self.settings.secret.encode(), f"unsub:{send_id}".encode(), _sha).hexdigest()[:32]
        return f"{send_id}.{sig}"


def move(c, ctx, lead, new_state, reason=None, actor="system"):
    """Atomic compare-and-set state transition. Returns False if not allowed."""
    old = c.execute("SELECT state FROM leads WHERE id=?", (lead["id"],)).fetchone()
    if not old or not can_transition(old["state"], new_state):
        return False
    now = ctx.clock()
    stamp = {"VERIFIED": "verified_at", "CONTACTED": "contacted_at", "REPLIED": "replied_at",
             "BOUNCED": "bounced_at"}.get(new_state)
    extra = f", {stamp}=COALESCE({stamp},{now:f})" if stamp else ""
    c.execute(f"UPDATE leads SET state=?, reason=?, updated_at=?{extra} WHERE id=? AND state=?",
              (new_state, reason, now, lead["id"], old["state"]))
    audit(c, lead["tenant_id"], f"lead.{new_state.lower()}", campaign_id=lead["campaign_id"],
          lead_id=lead["id"], actor=actor, detail=reason, at=now)
    if new_state in TERMINAL and new_state != "SEQUENCE_DONE":
        q.cancel_for_lead(c, lead["id"])
    return True


def is_suppressed(c, tenant_id, email) -> bool:
    email = normalize_email(email)
    if not email:
        return False
    domain = email.split("@")[1]
    return c.execute(
        "SELECT 1 FROM suppressions WHERE tenant_id=? AND ((kind='email' AND value=?) OR "
        "(kind='domain' AND value=?) OR (kind='hash' AND value=?))",
        (tenant_id, email, domain, sha256(email))).fetchone() is not None


def suppress(c, ctx, tenant_id, kind, value, reason, actor="system"):
    c.execute("INSERT OR IGNORE INTO suppressions VALUES (?,?,?,?,?)",
              (tenant_id, kind, value, reason, ctx.clock()))
    audit(c, tenant_id, "suppression.added", actor=actor, detail=f"{kind}: {reason}", at=ctx.clock())
    if kind == "hash":
        return
    where = "email=?" if kind == "email" else "substr(email, instr(email,'@')+1)=?"
    for lead in c.execute(f"SELECT * FROM leads WHERE tenant_id=? AND {where}", (tenant_id, value)).fetchall():
        move(c, ctx, lead, "UNSUBSCRIBED" if reason == "unsubscribe" else "SUPPRESSED", reason, actor)


def load(ctx, job):
    camp = ctx.db.one("SELECT * FROM campaigns WHERE id=?", job["campaign_id"])
    cfg = CampaignConfig.model_validate_json(camp["config"])
    lead = ctx.db.one("SELECT * FROM leads WHERE id=?", job["lead_id"]) if job["lead_id"] else None
    return camp, cfg, dict(lead) if lead else None


def throttle(ctx, name):
    """Shared per-provider fixed-window rate limit."""
    now = ctx.clock()
    window = int(now // 60)
    with ctx.db.tx() as c:
        row = c.execute("SELECT count FROM rate_windows WHERE name=? AND window=?", (name, window)).fetchone()
        if row and row["count"] >= ctx.settings.provider_per_minute:
            raise Defer((window + 1) * 60, f"{name} rate limit")
        c.execute("INSERT INTO rate_windows VALUES (?,?,1) ON CONFLICT(name,window) "
                  "DO UPDATE SET count=count+1", (name, window))


def finish(ctx, job, apply):
    with ctx.db.tx() as c:
        q.assert_leased(c, job)
        apply(c)
        row = c.execute("SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()
        if row["status"] == "leased":           # apply() may have cancelled it
            q.complete(c, job)


def advance(c, ctx, lead, new_state, next_queue):
    if move(c, ctx, lead, new_state):
        q.enqueue(c, tenant_id=lead["tenant_id"], campaign_id=lead["campaign_id"], queue=next_queue,
                  lead_id=lead["id"], now=ctx.clock())


def add_facts(c, ctx, lead, facts):
    for f in facts:
        c.execute("INSERT OR IGNORE INTO facts VALUES (?,?,?,?,?,?,?,?)",
                  (new_id(), lead["tenant_id"], lead["id"], f.kind, f.value, f.source, f.source_url, ctx.clock()))


def contacted_count(c, campaign_id):
    """THE TARGET METRIC: leads whose first email was accepted and did not hard-bounce."""
    return c.execute("SELECT COUNT(*) FROM leads WHERE campaign_id=? AND contacted_at IS NOT NULL "
                     "AND bounced_at IS NULL", (campaign_id,)).fetchone()[0]


# ---------------------------------------------------------------- stages

def discover(ctx, job):
    camp, cfg, _ = load(ctx, job)
    marks = ",".join("?" * len(TERMINAL))
    in_flight = ctx.db.scalar(
        f"SELECT COUNT(*) FROM leads WHERE campaign_id=? AND contacted_at IS NULL AND state NOT IN ({marks}) "
        "AND id NOT IN (SELECT lead_id FROM jobs WHERE status='dead' AND lead_id IS NOT NULL)",
        camp["id"], *TERMINAL)
    room = cfg.target_count - contacted_count(ctx.db.conn, camp["id"]) - in_flight
    found = []
    for name in cfg.sources:
        source = ctx.providers.sources.get(name)
        if source is None or room <= 0:
            continue
        throttle(ctx, f"source:{name}")
        row = ctx.db.one("SELECT cursor FROM source_cursors WHERE campaign_id=? AND source=?", camp["id"], name)
        records, cursor = source.discover(camp["id"], cfg, row["cursor"] if row else "",
                                          min(room, cfg.discovery_batch))
        room -= len(records)
        found.append((name, records, cursor))

    def apply(c):
        for name, records, cursor in found:
            c.execute("INSERT INTO source_cursors VALUES (?,?,?) ON CONFLICT(campaign_id,source) "
                      "DO UPDATE SET cursor=excluded.cursor", (camp["id"], name, cursor))
            for r in records:
                lead_id, now = new_id(), ctx.clock()
                inserted = c.execute(
                    "INSERT OR IGNORE INTO leads(id,tenant_id,campaign_id,state,external_key,raw,source,"
                    "source_url,collected_at,updated_at) VALUES (?,?,?,'DISCOVERED',?,?,?,?,?,?)",
                    (lead_id, camp["tenant_id"], camp["id"], r.external_key, json.dumps(r.data),
                     r.source, r.source_url, now, now)).rowcount
                if inserted:
                    q.enqueue(c, tenant_id=camp["tenant_id"], campaign_id=camp["id"], queue="extract",
                              lead_id=lead_id, now=now)
    finish(ctx, job, apply)


def extract(ctx, job):
    _, cfg, lead = load(ctx, job)
    raw = json.loads(lead["raw"] or "{}")
    f = {k: (str(raw.get(k) or "").strip()[:200] or None) for k in
         ("first_name", "last_name", "company", "title", "industry", "region")}
    f["domain"] = normalize_domain(raw.get("domain"))
    f["email"] = normalize_email(raw.get("email"))

    def apply(c):
        c.execute("UPDATE leads SET first_name=?,last_name=?,company=?,title=?,industry=?,region=?,"
                  "domain=?,email=? WHERE id=?", (*[f[k] for k in (
                      "first_name", "last_name", "company", "title", "industry", "region", "domain", "email")],
                                                  lead["id"]))
        if not (f["email"] or (f["first_name"] and f["domain"])):
            move(c, ctx, lead, "UNQUALIFIED", "needs an email, or a name and company domain")
            return
        for key, wanted in (("industry", cfg.industries), ("region", cfg.regions)):
            if wanted and (f[key] or "").lower() not in [w.lower() for w in wanted]:
                move(c, ctx, lead, "UNQUALIFIED", f"{key} does not match campaign criteria")
                return
        c.execute("UPDATE leads SET qualified_at=? WHERE id=?", (ctx.clock(), lead["id"]))
        advance(c, ctx, lead, "EXTRACTED", "dedupe")
    finish(ctx, job, apply)


def dedupe(ctx, job):
    _, _, lead = load(ctx, job)
    key = sha256(lead["email"] or person_key(lead["first_name"], lead["last_name"],
                                             lead["domain"], lead["company"]) or lead["id"])

    def apply(c):
        clash = c.execute(
            "SELECT 1 FROM leads WHERE campaign_id=? AND id<>? AND (dedupe_key=? OR (email IS NOT NULL AND email=?))"
            " AND dedupe_key IS NOT NULL", (lead["campaign_id"], lead["id"], key, lead["email"])).fetchone()
        contacted = lead["email"] and c.execute(
            "SELECT 1 FROM contact_history WHERE tenant_id=? AND email_hash=?",
            (lead["tenant_id"], sha256(lead["email"]))).fetchone()
        if clash or contacted:
            move(c, ctx, lead, "DUPLICATE", "already contacted" if contacted else "duplicate in campaign")
            return
        c.execute("UPDATE leads SET dedupe_key=? WHERE id=?", (key, lead["id"]))
        advance(c, ctx, lead, "DEDUPED", "enrich")
    finish(ctx, job, apply)


def enrich(ctx, job):
    _, _, lead = load(ctx, job)
    throttle(ctx, "enricher")
    facts = ctx.providers.enricher.enrich(lead)

    def apply(c):
        add_facts(c, ctx, lead, facts)
        advance(c, ctx, lead, "ENRICHED", "find_email")
    finish(ctx, job, apply)


def find_email(ctx, job):
    _, _, lead = load(ctx, job)
    email = lead["email"]
    if not email:
        throttle(ctx, "finder")
        email = normalize_email(ctx.providers.finder.find(lead))

    def apply(c):
        if not email:
            move(c, ctx, lead, "NO_EMAIL", "no authorised source supplied an address")
            return
        other = c.execute("SELECT 1 FROM leads WHERE campaign_id=? AND id<>? AND email=? AND state<>'DUPLICATE'",
                          (lead["campaign_id"], lead["id"], email)).fetchone()
        c.execute("UPDATE leads SET email=? WHERE id=?", (email, lead["id"]))
        if other and not lead["email"]:
            move(c, ctx, lead, "DUPLICATE", "discovered address already belongs to another lead")
        elif is_suppressed(c, lead["tenant_id"], email):
            move(c, ctx, lead, "SUPPRESSED", "on suppression list")
        else:
            advance(c, ctx, lead, "EMAIL_FOUND", "verify")
    finish(ctx, job, apply)


def verify(ctx, job):
    _, _, lead = load(ctx, job)
    throttle(ctx, "verifier")
    status = ctx.providers.verifier.verify(lead["email"])

    def apply(c):
        if status == "valid":
            advance(c, ctx, lead, "VERIFIED", "research")
        else:
            move(c, ctx, lead, "UNVERIFIED", f"verification result: {status}")
    finish(ctx, job, apply)


def research(ctx, job):
    _, _, lead = load(ctx, job)
    throttle(ctx, "researcher")
    facts = ctx.providers.researcher.research(lead)

    def apply(c):
        add_facts(c, ctx, lead, facts)
        advance(c, ctx, lead, "RESEARCHED", "personalize")
    finish(ctx, job, apply)


def send_run_at(c, ctx, cfg, lead_id, step):
    if step == 0:
        return ctx.clock()
    prev = c.execute("SELECT sent_at FROM sends WHERE lead_id=? AND step=?", (lead_id, step - 1)).fetchone()
    return prev["sent_at"] + cfg.steps[step].delay_days * 86400


def queue_send(c, ctx, cfg, lead, step, draft_id):
    q.enqueue(c, tenant_id=lead["tenant_id"], campaign_id=lead["campaign_id"], queue="send",
              lead_id=lead["id"], step=step, run_at=send_run_at(c, ctx, cfg, lead["id"], step),
              now=ctx.clock(), key=f"send:{draft_id}")


def personalize(ctx, job):
    camp, cfg, lead = load(ctx, job)
    step = job["step"]
    if step >= len(cfg.steps):                  # the sequence was shortened by an edit
        finish(ctx, job, lambda c: move(c, ctx, lead, "SEQUENCE_DONE"))
        return
    facts = [dict(f) for f in ctx.db.all("SELECT * FROM facts WHERE lead_id=?", lead["id"])]
    writer = ctx.providers.personalizers.get(cfg.personalizer)
    if writer is None:
        raise ProviderError("selected personalizer is not configured")
    throttle(ctx, "personalizer")
    line, used = writer.opening_line(lead, facts, cfg.tone)
    values = {"first_name": lead["first_name"] or "there", "company": lead["company"] or "your company",
              "opening_line": line, "sender_name": cfg.sender_name}

    def render(t):
        # Single pass so braces inside sourced data are never re-expanded.
        import re
        return re.sub(r"\{(first_name|company|opening_line|sender_name)\}", lambda m: values[m[1]], t)

    subject = " ".join(render(cfg.steps[step].subject).split())[:200]
    body = render(cfg.steps[step].body)
    status = "awaiting_review" if cfg.approval_policy == "review_each" else "ready"

    def apply(c):
        draft_id = new_id()
        c.execute("INSERT INTO drafts VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(lead_id,step) DO UPDATE SET "
                  "id=excluded.id, subject=excluded.subject, body=excluded.body, config_hash=excluded.config_hash,"
                  "fact_ids=excluded.fact_ids, generator=excluded.generator, status=excluded.status",
                  (draft_id, lead["tenant_id"], lead["id"], step, subject, body, camp["approved_hash"],
                   json.dumps(used), writer.name, status, ctx.clock()))
        if step == 0:
            move(c, ctx, lead, "AWAITING_REVIEW" if status == "awaiting_review" else "READY")
        if status == "ready":
            queue_send(c, ctx, cfg, lead, step, draft_id)
    finish(ctx, job, apply)


def next_window(cfg, ts):
    """Earliest time >= ts inside the campaign's sending window."""
    tz = ZoneInfo(cfg.timezone)
    local = datetime.fromtimestamp(ts, tz)
    for offset in range(9):
        day = local + timedelta(days=offset)
        start = day.replace(hour=cfg.window_start_hour, minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=cfg.window_end_hour - cfg.window_start_hour)
        if day.weekday() in cfg.weekdays and local < end:
            return max(ts, start.timestamp())
    return ts + 86400


def send(ctx, job):
    step = job["step"]
    reserved = {}
    with ctx.db.tx() as c:                     # gate + reservation are atomic with stop/pause/suppress
        q.assert_leased(c, job)
        camp, cfg, lead = load(ctx, job)
        now = ctx.clock()
        if camp["state"] != "RUNNING":
            raise Defer(now + 30, "campaign not running")
        if lead["state"] in OPTED_OUT or lead["state"] in ("DUPLICATE", "UNQUALIFIED", "REJECTED", "FAILED"):
            q.complete(c, job, "cancelled")
            return
        if is_suppressed(c, lead["tenant_id"], lead["email"]):
            move(c, ctx, lead, "SUPPRESSED", "on suppression list at send time")
            return
        prior = c.execute("SELECT * FROM sends WHERE lead_id=? AND step=?", (lead["id"], step)).fetchone()
        if prior and prior["status"] == "accepted":
            q.complete(c, job)
            return
        if prior and prior["status"] in ("sending", "unknown") and not ctx.providers.sender.supports_idempotency:
            c.execute("UPDATE sends SET status='unknown' WHERE id=?", (prior["id"],))
            audit(c, lead["tenant_id"], "send.needs_review", campaign_id=camp["id"], lead_id=lead["id"],
                  detail="delivery outcome unknown; not resent", at=now)
            q.complete(c, job, "dead")
            return
        draft = c.execute("SELECT * FROM drafts WHERE lead_id=? AND step=?", (lead["id"], step)).fetchone()
        if (not draft or draft["status"] != "ready" or camp["approved_hash"] is None
                or draft["config_hash"] != camp["approved_hash"] or cfg.approval_hash() != camp["approved_hash"]):
            # Content changed since this draft was made: regenerate under the current approval.
            q.complete(c, job, "cancelled")
            if step == 0:
                move(c, ctx, lead, "RESEARCHED", "draft outdated")
            q.enqueue(c, tenant_id=lead["tenant_id"], campaign_id=camp["id"], queue="personalize",
                      lead_id=lead["id"], step=step, now=now,
                      key=f"personalize:{lead['id']}:{step}:{new_id()}")
            return
        if step > 0:
            if ctx.settings.mode == "live" and ctx.settings.reply_detection == "none":
                raise Defer(now + 3600, "follow-up held: reply detection is not configured")
            due = send_run_at(c, ctx, cfg, lead["id"], step)
            if due > now:
                raise Defer(due, "follow-up not due")
        opens = next_window(cfg, now)
        if opens > now:
            raise Defer(opens, "outside sending window")
        domain = lead["email"].split("@")[1]
        day_ago = now - 86400                  # rolling 24h caps
        counted = "status<>'failed' AND reserved_at>? "
        if c.execute(f"SELECT COUNT(*) FROM sends WHERE campaign_id=? AND {counted}",
                     (camp["id"], day_ago)).fetchone()[0] >= cfg.daily_cap:
            raise Defer(now + 900, "daily cap reached")
        if c.execute(f"SELECT COUNT(*) FROM sends WHERE tenant_id=? AND recipient_domain=? AND {counted}",
                     (lead["tenant_id"], domain, day_ago)).fetchone()[0] >= cfg.per_domain_daily_cap:
            raise Defer(now + 900, "per-domain cap reached")
        if step == 0:
            sending = c.execute("SELECT COUNT(*) FROM sends WHERE campaign_id=? AND step=0 AND status='sending'",
                                (camp["id"],)).fetchone()[0]
            if contacted_count(c, camp["id"]) + sending >= cfg.target_count:
                raise Defer(now + 900, "target reached")
            owner = c.execute("SELECT lead_id FROM contact_history WHERE tenant_id=? AND email_hash=?",
                              (lead["tenant_id"], sha256(lead["email"]))).fetchone()
            if owner and owner["lead_id"] != lead["id"]:
                move(c, ctx, lead, "DUPLICATE", "already contacted by another campaign")
                return
            c.execute("INSERT OR IGNORE INTO contact_history VALUES (?,?,?,?)",
                      (lead["tenant_id"], sha256(lead["email"]), lead["id"], now))
        send_id = prior["id"] if prior else new_id()
        message_id = prior["message_id"] if prior else f"<{send_id}@{cfg.sender_email.split('@')[1]}>"
        c.execute("INSERT INTO sends(id,tenant_id,campaign_id,lead_id,step,message_id,recipient_domain,email_hash,"
                  "status,reserved_at) VALUES (?,?,?,?,?,?,?,?,'sending',?) ON CONFLICT(lead_id,step) DO UPDATE SET "
                  "status='sending', reserved_at=excluded.reserved_at",
                  (send_id, lead["tenant_id"], camp["id"], lead["id"], step, message_id, domain, sha256(lead["email"]), now))
        link = f"{ctx.settings.public_url.rstrip('/')}/u/{ctx.unsubscribe_token(send_id)}"
        reserved.update(cfg=cfg, lead=lead, send_id=send_id, mail=Mail(
            message_id, cfg.sender_name, cfg.sender_email, lead["email"], draft["subject"],
            f"{draft['body']}\n\n--\n{cfg.sender_name}\n{cfg.postal_address}\nUnsubscribe: {link}\n",
            {"List-Unsubscribe": f"<{link}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}))
    if not reserved:
        return

    cfg, lead, send_id, mail = (reserved[k] for k in ("cfg", "lead", "send_id", "mail"))
    try:
        # Last look before the irreversible call (a stop may have landed after reservation).
        with ctx.db.tx() as c:
            q.assert_leased(c, job)
            state = c.execute("SELECT state FROM campaigns WHERE id=?", (lead["campaign_id"],)).fetchone()["state"]
            if state != "RUNNING" or is_suppressed(c, lead["tenant_id"], lead["email"]):
                raise Rejected("cancelled before handoff")
        ctx.providers.sender.send(mail)
    except q.LeaseLost:
        _release(ctx, send_id, lead, step, "cancelled before handoff")
        return
    except ProviderError:
        _release(ctx, send_id, lead, step, "transient provider error")
        raise
    except Rejected as e:
        _release(ctx, send_id, lead, step, str(e))
        if str(e) == "cancelled before handoff":
            q.defer(ctx.db, job, ctx.clock() + 30, str(e))
            return

        def rejected(c):
            move(c, ctx, lead, "BOUNCED" if e.hard_bounce else "FAILED", str(e))
            if e.hard_bounce:
                suppress(c, ctx, lead["tenant_id"], "email", lead["email"], "hard_bounce")
        finish(ctx, job, rejected)
        return
    except AmbiguousSend:
        with ctx.db.tx() as c:
            c.execute("UPDATE sends SET status='unknown', error='ambiguous' WHERE id=?", (send_id,))
            audit(c, lead["tenant_id"], "send.needs_review", campaign_id=lead["campaign_id"], lead_id=lead["id"],
                  detail="delivery outcome unknown; not resent", at=ctx.clock())
            q.complete(c, job, "dead")
        return

    with ctx.db.tx() as c:
        # Record the fact of sending even if the job was cancelled meanwhile.
        accept(c, ctx, cfg, lead, send_id)
        c.execute("UPDATE jobs SET status='done', lease_owner=NULL, lease_until=NULL "
                  "WHERE id=? AND status='leased'", (job["id"],))


def accept(c, ctx, cfg, lead, send_id):
    """Record an accepted message and schedule what follows. Shared with manual resolution."""
    now = ctx.clock()
    c.execute("UPDATE sends SET status='accepted', sent_at=COALESCE(sent_at,?), error=NULL WHERE id=?",
              (now, send_id))
    step = c.execute("SELECT step FROM sends WHERE id=?", (send_id,)).fetchone()[0]
    audit(c, lead["tenant_id"], "send.accepted", campaign_id=lead["campaign_id"], lead_id=lead["id"],
          detail=f"step {step + 1}", at=now)
    move(c, ctx, lead, "CONTACTED")
    state = c.execute("SELECT state FROM leads WHERE id=?", (lead["id"],)).fetchone()
    campaign_state = c.execute("SELECT state FROM campaigns WHERE id=?", (lead["campaign_id"],)).fetchone()[0]
    if state and state["state"] == "CONTACTED" and campaign_state != "STOPPED":
        if step + 1 < len(cfg.steps):
            q.enqueue(c, tenant_id=lead["tenant_id"], campaign_id=lead["campaign_id"], queue="personalize",
                      lead_id=lead["id"], step=step + 1, now=now)
        else:
            move(c, ctx, lead, "SEQUENCE_DONE")


def _release(ctx, send_id, lead, step, why):
    """Nothing was handed over: mark failed so it doesn't consume caps or block other campaigns."""
    with ctx.db.tx() as c:
        c.execute("UPDATE sends SET status='failed', error=? WHERE id=?", (why, send_id))
        if step == 0:
            c.execute("DELETE FROM contact_history WHERE lead_id=?", (lead["id"],))


HANDLERS = {"discover": discover, "extract": extract, "dedupe": dedupe, "enrich": enrich,
            "find_email": find_email, "verify": verify, "research": research,
            "personalize": personalize, "send": send}
