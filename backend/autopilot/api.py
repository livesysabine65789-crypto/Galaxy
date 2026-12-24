"""Authenticated HTTP API, unsubscribe page and provider callbacks."""
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import secrets
import time

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

from . import pipeline, queue as q
from .db import audit, new_id
from .domain import (CONTROLS, CampaignConfig, EXCLUDED, OPTED_OUT, normalize_domain, normalize_email, sha256)

log = logging.getLogger("autopilot.api")
SESSION_SECONDS = 12 * 3600
MAX_BODY = 1_000_000


class ApiError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=200)
    password: str = Field(min_length=12, max_length=200)


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hash: str
    confirm: bool


class Suppression(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(max_length=254)


class CsvImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    csv: str = Field(max_length=900_000)
    source_note: str = Field(min_length=5, max_length=200)
    authorized: bool


class MailEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=200)
    type: str
    message_id: str = Field(max_length=300)


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}:{digest.hex()}"


def check_password(password, stored):
    salt, _ = stored.split(":")
    return hmac.compare_digest(hash_password(password, bytes.fromhex(salt)), stored)


async def body_of(request, model):
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_BODY:
            raise ApiError(413, "too_large", "Request body is too large")
    try:
        return model.model_validate_json(bytes(data))
    except ValidationError as e:
        msg = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:5])
        raise ApiError(422, "invalid", msg)


def create_app(ctx) -> Starlette:
    db, settings = ctx.db, ctx.settings

    def auth(request: Request):
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            raise ApiError(401, "unauthenticated", "Sign in required")
        row = db.one("SELECT * FROM sessions WHERE token_hash=? AND expires_at>?", sha256(header[7:]), ctx.clock())
        if not row:
            raise ApiError(401, "unauthenticated", "Session expired; sign in again")
        return row["tenant_id"], row["user_id"]

    def issue(user_id, tenant_id):
        token = secrets.token_urlsafe(32)
        with db.tx() as c:
            c.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                      (sha256(token), user_id, tenant_id, ctx.clock() + SESSION_SECONDS))
        return JSONResponse({"token": token, "expires_in": SESSION_SECONDS})

    async def register(request):
        data = await body_of(request, Credentials)
        email = normalize_email(data.email)
        if not email:
            raise ApiError(422, "invalid", "Invalid email address")
        pw = hash_password(data.password)
        with db.tx() as c:
            if not settings.allow_signup and c.execute("SELECT 1 FROM users").fetchone():
                raise ApiError(403, "signup_closed", "Registration is disabled on this server")
            if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                raise ApiError(409, "exists", "Could not create that account")
            tenant, user = new_id(), new_id()
            c.execute("INSERT INTO tenants VALUES (?,?,?)", (tenant, email.split("@")[1], ctx.clock()))
            c.execute("INSERT INTO users VALUES (?,?,?,?,?)", (user, tenant, email, pw, ctx.clock()))
        return issue(user, tenant)

    async def login(request):
        data = await body_of(request, Credentials)
        email = normalize_email(data.email) or ""
        if db.scalar("SELECT COUNT(*) FROM login_failures WHERE email=? AND at>?", email, ctx.clock() - 900) >= 5:
            raise ApiError(429, "locked", "Too many attempts; try again in 15 minutes")
        user = db.one("SELECT * FROM users WHERE email=?", email)
        if not user or not check_password(data.password, user["pw_hash"]):
            with db.tx() as c:
                c.execute("INSERT INTO login_failures VALUES (?,?)", (email, ctx.clock()))
            raise ApiError(401, "bad_credentials", "Email or password is incorrect")
        return issue(user["id"], user["tenant_id"])

    async def logout(request):
        auth(request)
        with db.tx() as c:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (sha256(request.headers["authorization"][7:]),))
        return JSONResponse({})

    def campaign(tenant, cid):
        row = db.one("SELECT * FROM campaigns WHERE id=? AND tenant_id=?", cid, tenant)
        if not row:
            raise ApiError(404, "not_found", "Campaign not found")
        return row

    def campaign_json(row):
        cfg = CampaignConfig.model_validate_json(row["config"])
        return {"id": row["id"], "name": row["name"], "state": row["state"], "config": cfg.model_dump(),
                "config_hash": cfg.approval_hash(), "approved": row["approved_hash"] == cfg.approval_hash(),
                "approved_at": row["approved_at"]}

    def check_providers(cfg):
        missing = [s for s in cfg.sources if s not in ctx.providers.sources]
        if missing:
            raise ApiError(422, "provider_unavailable", f"Sources unavailable in {settings.mode} mode: {missing}")
        if cfg.personalizer not in ctx.providers.personalizers:
            raise ApiError(422, "provider_unavailable", "The LLM personalizer is not configured on the server")

    async def campaigns(request):
        tenant, user = auth(request)
        if request.method == "GET":
            rows = db.all("SELECT * FROM campaigns WHERE tenant_id=? ORDER BY created_at DESC", tenant)
            return JSONResponse({"items": [campaign_json(r) for r in rows]})
        cfg = await body_of(request, CampaignConfig)
        check_providers(cfg)
        cid, now = new_id(), ctx.clock()
        with db.tx() as c:
            c.execute("INSERT INTO campaigns(id,tenant_id,name,config,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                      (cid, tenant, cfg.name, cfg.model_dump_json(), now, now))
            audit(c, tenant, "campaign.created", campaign_id=cid, actor=user, at=now)
        return JSONResponse(campaign_json(campaign(tenant, cid)), status_code=201)

    async def campaign_one(request):
        tenant, user = auth(request)
        cid = request.path_params["cid"]
        row = campaign(tenant, cid)
        if request.method == "PUT":
            cfg = await body_of(request, CampaignConfig)
            check_providers(cfg)
            with db.tx() as c:
                if campaign(tenant, cid)["state"] not in ("DRAFT", "APPROVED", "PAUSED"):
                    raise ApiError(409, "bad_state", "Pause the campaign before editing")
                # Any edit voids approval. A paused campaign drops back to DRAFT.
                c.execute("UPDATE campaigns SET name=?, config=?, state='DRAFT', approved_hash=NULL, "
                          "approved_by=NULL, approved_at=NULL, updated_at=? WHERE id=?",
                          (cfg.name, cfg.model_dump_json(), ctx.clock(), cid))
                audit(c, tenant, "campaign.edited", campaign_id=cid, actor=user, detail="approval cleared",
                      at=ctx.clock())
            row = campaign(tenant, cid)
        return JSONResponse(campaign_json(row))

    async def preview(request):
        tenant, _ = auth(request)
        data = campaign_json(campaign(tenant, request.path_params["cid"]))
        cfg = data["config"]
        sample = {"first_name": "Sample", "company": "Example Co", "sender_name": cfg["sender_name"],
                  "opening_line": "[one sentence quoting a sourced fact, or a neutral introduction]"}
        messages = []
        for i, step in enumerate(cfg["steps"]):
            m = {"step": i + 1, "delay_days": step["delay_days"], "subject": step["subject"], "body": step["body"]}
            for k, v in sample.items():
                m["subject"] = m["subject"].replace("{%s}" % k, v)
                m["body"] = m["body"].replace("{%s}" % k, v)
            m["body"] += f"\n\n--\n{cfg['sender_name']}\n{cfg['postal_address']}\nUnsubscribe: [unique link]\n"
            messages.append(m)
        policy = ("Every individual message is held until you approve it."
                  if cfg["approval_policy"] == "review_each" else
                  "You approve this template once. Messages that only fill its placeholders with sourced "
                  "data are sent automatically. Any edit voids the approval.")
        warnings = []
        if settings.mode == "test":
            warnings.append("TEST MODE: synthetic data, messages are recorded locally and never sent.")
        elif len(cfg["steps"]) > 1 and settings.reply_detection == "none":
            warnings.append("Follow-ups are held because reply detection is not configured.")
        return JSONResponse({"hash": data["config_hash"], "policy": policy, "messages": messages,
                             "warnings": warnings,
                             "target_definition": "Target = leads whose first email was accepted by the mail "
                                                  "provider and has not hard-bounced."})

    async def approve(request):
        tenant, user = auth(request)
        cid = request.path_params["cid"]
        data = await body_of(request, Approval)
        with db.tx() as c:
            row = campaign(tenant, cid)
            cfg = CampaignConfig.model_validate_json(row["config"])
            if row["state"] != "DRAFT":
                raise ApiError(409, "bad_state", "Only a draft campaign can be approved")
            if not data.confirm or data.hash != cfg.approval_hash():
                raise ApiError(409, "stale_review", "Review the current version before approving")
            c.execute("UPDATE campaigns SET state='APPROVED', approved_hash=?, approved_by=?, approved_at=?, "
                      "updated_at=? WHERE id=?", (data.hash, user, ctx.clock(), ctx.clock(), cid))
            audit(c, tenant, "campaign.approved", campaign_id=cid, actor=user, detail=data.hash, at=ctx.clock())
            stale = c.execute("SELECT d.id AS did, d.step, l.* FROM drafts d JOIN leads l ON l.id=d.lead_id "
                              "WHERE l.campaign_id=? AND d.status='awaiting_review' AND d.config_hash<>?",
                              (cid, data.hash)).fetchall()
            for d in stale:
                c.execute("DELETE FROM drafts WHERE id=?", (d["did"],))
                if d["step"] == 0:
                    pipeline.move(c, ctx, d, "RESEARCHED", "draft outdated")
                q.enqueue(c, tenant_id=tenant, campaign_id=cid, queue="personalize", lead_id=d["id"],
                          step=d["step"], now=ctx.clock(), key=f"personalize:{d['id']}:{d['step']}:{new_id()}")
        return JSONResponse(campaign_json(campaign(tenant, cid)))

    async def control(request):
        tenant, user = auth(request)
        cid, action = request.path_params["cid"], request.path_params["action"]
        if action not in CONTROLS:
            raise ApiError(404, "not_found", "Unknown action")
        allowed, target = CONTROLS[action]
        with db.tx() as c:
            row = campaign(tenant, cid)
            if row["state"] != target:          # repeating a control is a no-op
                if row["state"] not in allowed:
                    hint = " Review and approve it first." if row["state"] == "DRAFT" else ""
                    raise ApiError(409, "bad_state", f"Cannot {action} a {row['state']} campaign.{hint}")
                if target == "RUNNING" and row["approved_hash"] != CampaignConfig.model_validate_json(
                        row["config"]).approval_hash():
                    raise ApiError(409, "not_approved", "Campaign is not approved")
                c.execute("UPDATE campaigns SET state=?, updated_at=?, next_discovery_at=CASE WHEN ?='start' "
                          "THEN 0 ELSE next_discovery_at END WHERE id=?", (target, ctx.clock(), action, cid))
                if action == "stop":
                    q.cancel_for_campaign(c, cid)
                audit(c, tenant, f"campaign.{action}", campaign_id=cid, actor=user, at=ctx.clock())
        return JSONResponse(campaign_json(campaign(tenant, cid)))

    async def stats(request):
        tenant, _ = auth(request)
        row = campaign(tenant, request.path_params["cid"])
        cid = row["id"]
        leads = db.all("SELECT state, COUNT(*) n FROM leads WHERE campaign_id=? GROUP BY state", cid)
        by_state = {r["state"]: r["n"] for r in leads}
        col = lambda name: db.scalar(f"SELECT COUNT(*) FROM leads WHERE campaign_id=? AND {name} IS NOT NULL", cid)
        queues = {}
        for r in db.all("SELECT queue, status, COUNT(*) n FROM jobs WHERE campaign_id=? AND status IN "
                        "('queued','leased','dead') GROUP BY queue, status", cid):
            queues.setdefault(r["queue"], {"queued": 0, "leased": 0, "dead": 0})[r["status"]] = r["n"]
        heartbeat = db.scalar("SELECT MAX(at) FROM worker_heartbeats")
        errors = [dict(r) for r in db.all(
            "SELECT queue, last_error AS error, status FROM jobs WHERE campaign_id=? AND last_error IS NOT NULL "
            "AND status IN ('queued','dead') ORDER BY id DESC LIMIT 5", cid)]
        return JSONResponse({
            "state": row["state"],
            "target": CampaignConfig.model_validate_json(row["config"]).target_count,
            "counts": {
                "discovered": sum(by_state.values()), "qualified": col("qualified_at"),
                "verified": col("verified_at"), "ready": by_state.get("READY", 0),
                "awaiting_review": db.scalar(
                    "SELECT COUNT(*) FROM drafts d JOIN leads l ON l.id=d.lead_id WHERE l.campaign_id=? "
                    "AND d.status='awaiting_review'", cid),
                "contacted": pipeline.contacted_count(db.conn, cid),
                "sent_messages": db.scalar(
                    "SELECT COUNT(*) FROM sends WHERE campaign_id=? AND status='accepted'", cid),
                "needs_review_sends": db.scalar(
                    "SELECT COUNT(*) FROM sends WHERE campaign_id=? AND status='unknown'", cid),
                "replied": col("replied_at"), "bounced": col("bounced_at"),
                "suppressed": by_state.get("SUPPRESSED", 0) + by_state.get("UNSUBSCRIBED", 0),
                "excluded": sum(by_state.get(s, 0) for s in EXCLUDED)},
            "queues": queues, "errors": errors,
            "worker_online": bool(heartbeat and ctx.clock() - heartbeat < 30),
            "as_of": ctx.clock()})

    def page(request):
        try:
            return max(0, int(request.query_params.get("offset", 0)))
        except ValueError:
            raise ApiError(422, "invalid", "offset must be a number")

    async def leads(request):
        tenant, _ = auth(request)
        cid = campaign(tenant, request.path_params["cid"])["id"]
        rows = db.all("SELECT id,state,reason,first_name,last_name,company,email,source FROM leads "
                      "WHERE tenant_id=? AND campaign_id=? ORDER BY updated_at DESC, id LIMIT 100 OFFSET ?",
                      tenant, cid, page(request))
        return JSONResponse({"items": [dict(r) for r in rows]})

    def lead_row(tenant, lid):
        row = db.one("SELECT * FROM leads WHERE id=? AND tenant_id=?", lid, tenant)
        if not row:
            raise ApiError(404, "not_found", "Lead not found")
        return row

    async def lead_one(request):
        tenant, user = auth(request)
        lead = lead_row(tenant, request.path_params["lid"])
        if request.method == "DELETE":
            with db.tx() as c:
                q.cancel_for_lead(c, lead["id"])
                for r in c.execute("SELECT id,data FROM import_rows WHERE campaign_id=?",
                                   (lead["campaign_id"],)).fetchall():
                    if lead["email"] and normalize_email(json.loads(r["data"]).get("email")) == lead["email"]:
                        c.execute("DELETE FROM import_rows WHERE id=?", (r["id"],))
                c.execute("DELETE FROM test_outbox WHERE recipient=?", (lead["email"],))
                c.execute("DELETE FROM leads WHERE id=?", (lead["id"],))
                audit(c, tenant, "lead.deleted", campaign_id=lead["campaign_id"], actor=user, at=ctx.clock())
            return JSONResponse({})
        data = {k: lead[k] for k in lead.keys() if k not in ("raw", "dedupe_key", "external_key", "tenant_id")}
        return JSONResponse({
            "lead": data,
            "facts": [dict(r) for r in db.all(
                "SELECT id,kind,value,source,source_url,collected_at FROM facts WHERE lead_id=?", lead["id"])],
            "drafts": [dict(r, fact_ids=json.loads(r["fact_ids"])) for r in db.all(
                "SELECT id,step,subject,body,status,generator,fact_ids FROM drafts WHERE lead_id=? ORDER BY step",
                lead["id"])],
            "sends": [dict(r) for r in db.all(
                "SELECT step,status,sent_at FROM sends WHERE lead_id=? ORDER BY step", lead["id"])],
            "timeline": [dict(r) for r in db.all(
                "SELECT action,detail,at FROM activities WHERE lead_id=? ORDER BY id", lead["id"])]})

    async def mark_replied(request):
        tenant, user = auth(request)
        lead = lead_row(tenant, request.path_params["lid"])
        with db.tx() as c:
            pipeline.move(c, ctx, lead, "REPLIED", "marked by user", actor=user)
        return JSONResponse({})

    async def resolve_send(request):
        """A human checked the mail provider and says what happened to an 'unknown' send."""
        tenant, user = auth(request)
        outcome = request.path_params["outcome"]
        if outcome not in ("delivered", "not_delivered"):
            raise ApiError(404, "not_found", "Unknown outcome")
        with db.tx() as c:
            lead = lead_row(tenant, request.path_params["lid"])
            sent = c.execute("SELECT * FROM sends WHERE lead_id=? AND status='unknown'", (lead["id"],)).fetchone()
            if not sent:
                raise ApiError(409, "bad_state", "No send is waiting for review")
            camp = campaign(tenant, lead["campaign_id"])
            audit(c, tenant, f"send.resolved_{outcome}", campaign_id=camp["id"], lead_id=lead["id"],
                  actor=user, at=ctx.clock())
            if outcome == "delivered":
                pipeline.accept(c, ctx, CampaignConfig.model_validate_json(camp["config"]), lead, sent["id"])
            else:
                c.execute("UPDATE sends SET status='failed' WHERE id=?", (sent["id"],))
                if camp["state"] != "STOPPED":
                    c.execute("UPDATE jobs SET status='queued', attempts=0, run_at=?, last_error=NULL "
                              "WHERE lead_id=? AND queue='send' AND step=? AND status='dead'",
                              (ctx.clock(), lead["id"], sent["step"]))
        return JSONResponse({})

    async def retry_dead(request):
        tenant, user = auth(request)
        row = campaign(tenant, request.path_params["cid"])
        if row["state"] in ("STOPPED", "COMPLETED"):
            raise ApiError(409, "bad_state", "Campaign has ended")
        with db.tx() as c:          # sends with unknown outcome are excluded: resolve those individually
            n = c.execute("UPDATE jobs SET status='queued', attempts=0, run_at=? WHERE campaign_id=? AND "
                          "status='dead' AND NOT (queue='send' AND lead_id IN "
                          "(SELECT lead_id FROM sends WHERE status='unknown' AND lead_id IS NOT NULL))",
                          (ctx.clock(), row["id"])).rowcount
            audit(c, tenant, "jobs.retried", campaign_id=row["id"], actor=user, detail=str(n), at=ctx.clock())
        return JSONResponse({"retried": n})

    async def drafts(request):
        tenant, _ = auth(request)
        cid = campaign(tenant, request.path_params["cid"])["id"]
        rows = db.all("SELECT d.id,d.step,d.subject,d.body,d.generator,l.id AS lead_id,l.email FROM drafts d "
                      "JOIN leads l ON l.id=d.lead_id WHERE d.tenant_id=? AND l.campaign_id=? AND "
                      "d.status='awaiting_review' ORDER BY d.created_at LIMIT 100", tenant, cid)
        return JSONResponse({"items": [dict(r) for r in rows]})

    async def decide_draft(request):
        tenant, user = auth(request)
        decision = request.path_params["decision"]
        if decision not in ("approve", "reject"):
            raise ApiError(404, "not_found", "Unknown action")
        with db.tx() as c:
            d = c.execute("SELECT * FROM drafts WHERE id=? AND tenant_id=?",
                          (request.path_params["did"], tenant)).fetchone()
            if not d:
                raise ApiError(404, "not_found", "Draft not found")
            if d["status"] != "awaiting_review":
                raise ApiError(409, "bad_state", "Draft was already decided")
            lead = lead_row(tenant, d["lead_id"])
            camp = campaign(tenant, lead["campaign_id"])
            if camp["approved_hash"] != d["config_hash"] or lead["state"] in OPTED_OUT | EXCLUDED:
                raise ApiError(409, "stale_review", "This draft is outdated or the lead is no longer eligible")
            status = "ready" if decision == "approve" else "rejected"
            c.execute("UPDATE drafts SET status=? WHERE id=?", (status, d["id"]))
            audit(c, tenant, f"draft.{status}", campaign_id=camp["id"], lead_id=lead["id"], actor=user,
                  at=ctx.clock())
            if decision == "approve":
                if d["step"] == 0:
                    pipeline.move(c, ctx, lead, "READY", actor=user)
                cfg = CampaignConfig.model_validate_json(camp["config"])
                pipeline.queue_send(c, ctx, cfg, lead, d["step"], d["id"])
            else:
                pipeline.move(c, ctx, lead, "REJECTED" if d["step"] == 0 else "SEQUENCE_DONE",
                              "draft rejected", actor=user)
        return JSONResponse({})

    async def import_csv(request):
        tenant, user = auth(request)
        cid = campaign(tenant, request.path_params["cid"])["id"]
        data = await body_of(request, CsvImport)
        if not data.authorized:
            raise ApiError(422, "not_authorized", "Confirm you are authorised to use this data")
        columns = {"first_name", "last_name", "company", "domain", "title", "industry", "region", "email",
                   "source_url", "company_focus", "recent_news"}
        try:
            reader = csv.DictReader(io.StringIO(data.csv), strict=True)
            if not set(reader.fieldnames or []) & {"email", "domain"}:
                raise ApiError(422, "invalid", "CSV needs a header row with 'email' or 'domain'")
            rows = [{k: v.strip() for k, v in r.items() if k in columns and v} for r in reader]
        except csv.Error:
            raise ApiError(422, "invalid", "Malformed CSV")
        rows = [r for r in rows if r][:10000]
        with db.tx() as c:
            for r in rows:
                c.execute("INSERT INTO import_rows(tenant_id,campaign_id,data,source_note,imported_at) "
                          "VALUES (?,?,?,?,?)", (tenant, cid, json.dumps(r), data.source_note, ctx.clock()))
            c.execute("UPDATE campaigns SET next_discovery_at=0 WHERE id=?", (cid,))
            audit(c, tenant, "data.imported", campaign_id=cid, actor=user, detail=f"{len(rows)} rows",
                  at=ctx.clock())
        return JSONResponse({"imported": len(rows)})

    async def activity(request):
        tenant, _ = auth(request)
        cid = campaign(tenant, request.path_params["cid"])["id"]
        rows = db.all("SELECT action,detail,at,lead_id FROM activities WHERE tenant_id=? AND campaign_id=? "
                      "ORDER BY id DESC LIMIT 100 OFFSET ?", tenant, cid, page(request))
        return JSONResponse({"items": [dict(r) for r in rows]})

    async def suppressions(request):
        tenant, user = auth(request)
        if request.method == "POST":
            data = await body_of(request, Suppression)
            if "@" in data.value:
                kind, value = "email", normalize_email(data.value)
            else:
                kind, value = "domain", normalize_domain(data.value)
            if not value:
                raise ApiError(422, "invalid", "Enter an email address or a domain")
            with db.tx() as c:
                pipeline.suppress(c, ctx, tenant, kind, value, "manual", actor=user)
        rows = db.all("SELECT kind,value,reason,created_at FROM suppressions WHERE tenant_id=? "
                      "ORDER BY created_at DESC LIMIT 200 OFFSET ?", tenant, page(request))
        return JSONResponse({"items": [dict(r) for r in rows]})

    async def integrations(request):
        auth(request)
        live = settings.mode == "live"
        item = lambda name, status, note: {"name": name, "status": status, "note": note}
        return JSONResponse({"mode": settings.mode, "items": [
            item("Lead source: CSV import", "connected", "User-supplied, authorised data"),
            item("Lead source: demo", "off" if live else "test", "Synthetic .test records"),
            item("Email finder", "configured" if settings.finder_url else ("off" if live else "test"),
                 "Generic HTTP adapter" if settings.finder_url else "No addresses are guessed"),
            item("Email verifier", "configured" if live else "test", "Required before any send"),
            item("Mail sender", "configured" if live else "test", "SMTP" if live else "Local outbox"),
            item("Reply/bounce callbacks",
                 "configured" if settings.webhook_secret else "off", "Signed webhook"),
            item("LLM personalizer", "configured" if "llm" in ctx.providers.personalizers else "off",
                 "Per-message review required")],
            "note": "'configured' means settings are present; it does not prove the vendor is reachable."})

    def opt_out(c, sent, reason):
        lead = c.execute("SELECT * FROM leads WHERE id=?", (sent["lead_id"],)).fetchone()
        if lead:
            pipeline.suppress(c, ctx, sent["tenant_id"], "email", lead["email"], reason)
        else:                                   # lead deleted or purged: keep only the hash
            pipeline.suppress(c, ctx, sent["tenant_id"], "hash", sent["email_hash"], reason)

    async def mail_webhook(request):
        raw = await request.body()
        ts = request.headers.get("x-timestamp", "")
        if not settings.webhook_secret or len(raw) > MAX_BODY:
            raise ApiError(404, "not_found", "Not enabled")
        expected = hmac.new(settings.webhook_secret.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
        if not (ts.isdigit() and abs(ctx.clock() - int(ts)) < 300 and hmac.compare_digest(
                expected.encode(), request.headers.get("x-signature", "").encode())):
            raise ApiError(401, "bad_signature", "Invalid signature")
        try:
            ev = MailEvent.model_validate_json(raw)
        except ValidationError:
            raise ApiError(422, "invalid", "Invalid event")
        with db.tx() as c:
            if not c.execute("INSERT OR IGNORE INTO webhook_events VALUES (?,?)", (ev.id, ctx.clock())).rowcount:
                return JSONResponse({"status": "duplicate"})
            sent = c.execute("SELECT * FROM sends WHERE message_id=?", (ev.message_id,)).fetchone()
            if not sent:
                return JSONResponse({"status": "ignored"})
            if not sent["lead_id"]:
                if ev.type in ("hard_bounce", "unsubscribed", "complaint"):
                    opt_out(c, sent, "hard_bounce" if ev.type == "hard_bounce" else "unsubscribe")
                return JSONResponse({"status": "ok"})
            lead = c.execute("SELECT * FROM leads WHERE id=?", (sent["lead_id"],)).fetchone()
            if sent["status"] != "accepted":   # a callback proves the provider had the message
                c.execute("UPDATE sends SET status='accepted', sent_at=COALESCE(sent_at,?) WHERE id=?",
                          (ctx.clock(), sent["id"]))
            if ev.type == "replied":
                pipeline.move(c, ctx, lead, "REPLIED", "reply received")
            elif ev.type == "hard_bounce":
                c.execute("UPDATE leads SET bounced_at=COALESCE(bounced_at,?) WHERE id=?", (ctx.clock(), lead["id"]))
                pipeline.move(c, ctx, lead, "BOUNCED", "hard bounce")
                opt_out(c, sent, "hard_bounce")
            elif ev.type in ("unsubscribed", "complaint"):
                opt_out(c, sent, "unsubscribe")
        return JSONResponse({"status": "ok"})

    async def unsubscribe(request):
        token = request.path_params["token"]
        send_id = token.split(".")[0]
        if not hmac.compare_digest(token.encode(), ctx.unsubscribe_token(send_id).encode()):
            raise ApiError(404, "not_found", "Invalid link")
        if request.method == "GET":            # link scanners must not unsubscribe anyone
            return HTMLResponse(f'<meta name=viewport content="width=device-width"><h1>Unsubscribe</h1>'
                                f'<form method=post action="{html.escape(request.url.path)}">'
                                f'<button>Confirm unsubscribe</button></form>')
        with db.tx() as c:
            sent = c.execute("SELECT * FROM sends WHERE id=?", (send_id,)).fetchone()
            if sent:
                opt_out(c, sent, "unsubscribe")
        return HTMLResponse("<h1>You are unsubscribed</h1>")

    async def health(request):
        db.scalar("SELECT 1")
        hb = db.scalar("SELECT MAX(at) FROM worker_heartbeats")
        return JSONResponse({"status": "ok", "mode": settings.mode,
                             "worker_online": bool(hb and ctx.clock() - hb < 30)})

    async def metrics(request):
        given = request.headers.get("authorization", "")
        if not settings.metrics_token or not hmac.compare_digest(
                given.encode(), f"Bearer {settings.metrics_token}".encode()):
            raise ApiError(404, "not_found", "Not found")
        lines = [f'autopilot_jobs{{queue="{r["queue"]}",status="{r["status"]}"}} {r["n"]}' for r in
                 db.all("SELECT queue,status,COUNT(*) n FROM jobs GROUP BY queue,status")]
        lines += [f'autopilot_sends{{status="{r["status"]}"}} {r["n"]}' for r in
                  db.all("SELECT status,COUNT(*) n FROM sends GROUP BY status")]
        oldest = db.scalar("SELECT MIN(j.run_at) FROM jobs j JOIN campaigns k ON k.id=j.campaign_id "
                           "WHERE j.status='queued' AND k.state='RUNNING' AND j.run_at<=?", ctx.clock())
        lines.append(f"autopilot_oldest_due_job_seconds {max(0, ctx.clock() - oldest) if oldest else 0:.0f}")
        return PlainTextResponse("\n".join(lines) + "\n")

    async def on_api_error(request, e):
        return JSONResponse({"error": {"code": e.code, "message": e.message}}, status_code=e.status)

    async def on_error(request, e):
        log.error(json.dumps({"event": "api.error", "error": type(e).__name__}))
        return JSONResponse({"error": {"code": "internal", "message": "Server error"}}, status_code=500)

    c = "/v1/campaigns/{cid}"
    routes = [
        Route("/healthz", health), Route("/metrics", metrics),
        Route("/v1/auth/register", register, methods=["POST"]),
        Route("/v1/auth/login", login, methods=["POST"]),
        Route("/v1/auth/logout", logout, methods=["POST"]),
        Route("/v1/campaigns", campaigns, methods=["GET", "POST"]),
        Route(c, campaign_one, methods=["GET", "PUT"]),
        Route(c + "/preview", preview), Route(c + "/approve", approve, methods=["POST"]),
        Route(c + "/control/{action}", control, methods=["POST"]),
        Route(c + "/stats", stats), Route(c + "/leads", leads), Route(c + "/activity", activity),
        Route(c + "/drafts", drafts), Route(c + "/import", import_csv, methods=["POST"]),
        Route("/v1/drafts/{did}/{decision}", decide_draft, methods=["POST"]),
        Route("/v1/leads/{lid}", lead_one, methods=["GET", "DELETE"]),
        Route("/v1/leads/{lid}/replied", mark_replied, methods=["POST"]),
        Route("/v1/leads/{lid}/send/{outcome}", resolve_send, methods=["POST"]),
        Route(c + "/retry-dead", retry_dead, methods=["POST"]),
        Route("/v1/suppressions", suppressions, methods=["GET", "POST"]),
        Route("/v1/integrations", integrations),
        Route("/v1/webhooks/mail", mail_webhook, methods=["POST"]),
        Route("/u/{token}", unsubscribe, methods=["GET", "POST"]),
    ]
    return Starlette(routes=routes, exception_handlers={ApiError: on_api_error, Exception: on_error})
