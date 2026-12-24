import hashlib
import hmac
import json
import smtplib
import socket
import threading
import time
from datetime import datetime, timezone

import pytest
import requests
import uvicorn

from autopilot import pipeline, providers, queue as q, worker
from autopilot.api import create_app
from autopilot.config import ConfigError, Settings
from autopilot.db import Database
from autopilot.domain import QUEUES, can_transition, normalize_domain, normalize_email

SECRET, HOOK = "s" * 32, "w" * 32
PASSWORD = "correct-horse-battery"


class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 5, 10, tzinfo=timezone.utc).timestamp()   # a Monday

    def __call__(self):
        return self.now


class Harness:
    def __init__(self, path, **over):
        self.clock = Clock()
        settings = Settings(db_path=str(path), secret=SECRET, webhook_secret=HOOK,
                            allow_signup=True, provider_per_minute=10_000, **over).validate()
        self.db = Database(settings.db_path)
        self.db.migrate()
        self.ctx = pipeline.Ctx(self.db, settings, providers.build(settings, self.db), self.clock)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(create_app(self.ctx), log_level="critical"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, daemon=True)
        self.thread.start()
        while not self.server.started:
            time.sleep(0.01)
        self.http = self.login("owner@acme.test")

    def close(self):
        self.server.should_exit = True
        self.thread.join(5)

    def login(self, email):
        s = requests.Session()
        r = s.post(self.url + "/v1/auth/register", json={"email": email, "password": PASSWORD})
        s.headers["Authorization"] = "Bearer " + r.json()["token"]
        return s

    def relogin(self):
        r = requests.post(self.url + "/v1/auth/login", json={"email": "owner@acme.test", "password": PASSWORD})
        self.http.headers["Authorization"] = "Bearer " + r.json()["token"]

    def call(self, method, path, http=None, expect=200, **kw):
        r = (http or self.http).request(method, self.url + path, **kw)
        assert r.status_code == expect, (r.status_code, r.text)
        return r.json()

    def config(self, **over):
        base = dict(name="t", objective="Intro call", audience="Ops leads", target_count=3, sources=["demo"],
                    sender_name="Sam", sender_email="sam@acme.test", postal_address="1 Test Street, Testville",
                    weekdays=[0, 1, 2, 3, 4, 5, 6], window_start_hour=0, window_end_hour=24,
                    steps=[{"subject": "Hello {company}", "body": "Hi {first_name},\n{opening_line}\nThanks."},
                           {"subject": "Again", "body": "Hi {first_name}, following up once.", "delay_days": 2}])
        return {**base, **over}

    def campaign(self, start=True, **over):
        camp = self.call("POST", "/v1/campaigns", json=self.config(**over), expect=201)
        if start:
            self.approve(camp)
            self.control(camp, "start")
        return camp

    def approve(self, camp):
        self.call("POST", f"/v1/campaigns/{camp['id']}/approve",
                  json={"hash": camp["config_hash"], "confirm": True})

    def control(self, camp, action, expect=200):
        return self.call("POST", f"/v1/campaigns/{camp['id']}/control/{action}", expect=expect)

    def stats(self, camp):
        return self.call("GET", f"/v1/campaigns/{camp['id']}/stats")

    def drain(self, queues=QUEUES, tick=True):
        if tick:
            worker.tick(self.ctx)
        while any([worker.run_one(self.ctx, name, "w1") for name in queues]):
            pass

    def outbox(self):
        return self.db.all("SELECT * FROM test_outbox")


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path / "t.db")
    yield harness
    harness.close()


# ---- pure rules

def test_state_machine():
    assert can_transition("DISCOVERED", "EXTRACTED")
    assert not can_transition("DISCOVERED", "READY")
    assert can_transition("CONTACTED", "REPLIED")
    assert not can_transition("UNSUBSCRIBED", "READY")
    assert not can_transition("DUPLICATE", "EXTRACTED")


def test_normalization():
    assert normalize_email(" Jo.Smith+x@GoogleMail.com ") == "josmith@gmail.com"
    assert normalize_email("a@b\r\nBcc: x@y.com") is None
    assert normalize_domain("https://WWW.Acme.test/about?q=1") == "acme.test"


def test_config_validation():
    with pytest.raises(ConfigError):
        Settings(secret="short").validate()
    with pytest.raises(ConfigError):
        Settings(secret=SECRET, mode="live").validate()


# ---- workflow

def test_end_to_end_with_followup_and_completion(h):
    camp = h.campaign()
    h.drain()
    assert h.stats(camp)["counts"]["contacted"] == 3
    assert len(h.outbox()) == 3
    mail = h.outbox()[0]
    assert "workflow tooling" in mail["body"] and "Unsubscribe: http" in mail["body"]
    h.clock.now += 3 * 86400
    h.drain()
    h.drain()
    assert len(h.outbox()) == 6
    h.relogin()
    assert h.stats(camp)["state"] == "COMPLETED"


def test_stages_do_not_wait_for_batch(h):
    camp = h.campaign()
    worker.tick(h.ctx)
    for name in QUEUES:            # a single job per stage carries one lead all the way
        worker.run_one(h.ctx, name, "w1")
    assert len(h.outbox()) == 1
    assert h.stats(camp)["queues"]["extract"]["queued"] == 2


def test_approval_gate(h):
    camp = h.campaign(start=False)
    h.control(camp, "start", expect=409)
    h.call("POST", f"/v1/campaigns/{camp['id']}/approve", json={"hash": "wrong", "confirm": True}, expect=409)
    h.approve(camp)
    h.call("PUT", f"/v1/campaigns/{camp['id']}", json=h.config(objective="Changed objective"))
    h.control(camp, "start", expect=409)


def test_edit_while_paused_requires_reapproval_and_new_drafts(h):
    camp = h.campaign()
    h.drain(queues=[n for n in QUEUES if n != "send"])
    h.control(camp, "pause")
    new = h.config()
    new["steps"][0]["subject"] = "Revised {company}"
    camp = h.call("PUT", f"/v1/campaigns/{camp['id']}", json=new)
    h.control(camp, "resume", expect=409)
    h.approve(camp)
    h.control(camp, "start")
    h.drain()
    h.drain()
    assert h.outbox() and all(m["subject"].startswith(("Revised", "Again")) for m in h.outbox())


def test_review_each_holds_messages(h):
    camp = h.campaign(approval_policy="review_each")
    h.drain()
    assert not h.outbox()
    items = h.call("GET", f"/v1/campaigns/{camp['id']}/drafts")["items"]
    h.call("POST", f"/v1/drafts/{items[0]['id']}/approve")
    h.drain()
    assert len(h.outbox()) == 1


@pytest.mark.parametrize("action", ["pause", "stop"])
def test_pause_and_stop_prevent_sends(h, action):
    camp = h.campaign()
    h.drain(queues=[n for n in QUEUES if n != "send"])
    h.control(camp, action)
    h.drain()
    assert not h.outbox()
    if action == "pause":
        h.control(camp, "resume")
        h.drain()
        assert len(h.outbox()) == 3


def test_stop_between_claim_and_send(h):
    camp = h.campaign()
    h.drain(queues=[n for n in QUEUES if n != "send"])
    job = q.claim(h.db, "send", "w1", h.clock(), 120)
    h.control(camp, "stop")
    with pytest.raises(q.LeaseLost):
        pipeline.send(h.ctx, job)
    assert not h.outbox()


def test_suppression_checked_at_send_time(h):
    camp = h.campaign()
    h.drain(queues=[n for n in QUEUES if n != "send"])
    h.call("POST", "/v1/suppressions", json={"value": "demo-company-0.test"})
    h.drain()
    assert len(h.outbox()) == 2
    assert h.stats(camp)["counts"]["suppressed"] == 1


def signed(h, event):
    raw = json.dumps(event).encode()
    ts = str(int(h.clock()))
    sig = hmac.new(HOOK.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return requests.post(h.url + "/v1/webhooks/mail", data=raw, headers={"x-timestamp": ts, "x-signature": sig})


@pytest.mark.parametrize("kind", ["replied", "hard_bounce", "unsubscribed"])
def test_callbacks_cancel_followups_and_are_idempotent(h, kind):
    camp = h.campaign()
    h.drain()
    mid = h.outbox()[0]["message_id"]
    event = {"id": "e1", "type": kind, "message_id": mid}
    assert signed(h, event).json()["status"] == "ok"
    assert signed(h, event).json()["status"] == "duplicate"
    assert signed(h, {"id": "e2", "type": "delivered", "message_id": mid}).status_code == 200
    h.clock.now += 3 * 86400
    h.drain()
    assert sum(m["subject"] == "Again" for m in h.outbox()) == 2
    h.relogin()
    assert h.stats(camp)["state"] in ("RUNNING", "COMPLETED")


def test_webhook_rejects_bad_signature(h):
    r = requests.post(h.url + "/v1/webhooks/mail", data=b"{}", headers={"x-timestamp": "1", "x-signature": "no"})
    assert r.status_code == 401


def test_unsubscribe_needs_post(h):
    h.campaign()
    h.drain()
    link = h.outbox()[0]["body"].split("Unsubscribe: ")[1].strip()
    path = link.replace("http://localhost:8080", h.url)
    requests.get(path)
    assert not h.call("GET", "/v1/suppressions")["items"]
    assert requests.post(path).status_code == 200
    assert h.call("GET", "/v1/suppressions")["items"][0]["reason"] == "unsubscribe"
    assert requests.post(path + "0").status_code == 404


def test_daily_and_domain_caps(h):
    camp = h.campaign(daily_cap=2)
    h.drain()
    assert len(h.outbox()) == 2
    h.clock.now += 86400 + 1000
    h.drain()
    assert len(h.outbox()) == 3


def test_sending_window(h):
    h.campaign(window_start_hour=12, window_end_hour=13)
    h.drain()
    assert not h.outbox()
    h.clock.now += 2 * 3600
    h.drain()
    assert len(h.outbox()) == 3


def test_provider_rate_limit_defers_without_using_attempts(h):
    object.__setattr__(h.ctx.settings, "provider_per_minute", 1)
    h.campaign()
    h.drain()
    assert h.db.scalar("SELECT COUNT(*) FROM jobs WHERE last_error LIKE '%rate limit' AND attempts=0") > 0
    assert not h.db.scalar("SELECT COUNT(*) FROM jobs WHERE status='dead'")


def test_cross_campaign_duplicate(h):
    h.campaign()
    h.drain()
    second = h.campaign()
    h.drain()
    assert len(h.outbox()) == 3
    assert h.stats(second)["counts"]["excluded"] >= 3


def test_csv_import_dedupes_and_keeps_provenance(h):
    camp = h.campaign(start=False, sources=["csv"])
    rows = "email,first_name,company\nana@x.test,Ana,X\nANA+promo@x.test,Ana,X\nbad,Bo,Y\n"
    h.call("POST", f"/v1/campaigns/{camp['id']}/import",
           json={"csv": rows, "source_note": "event sign-up sheet", "authorized": True})
    h.approve(camp)
    h.control(camp, "start")
    h.drain()
    assert len(h.outbox()) == 1
    lead = next(x for x in h.call("GET", f"/v1/campaigns/{camp['id']}/leads")["items"] if x["state"] == "CONTACTED")
    detail = h.call("GET", f"/v1/leads/{lead['id']}")
    assert detail["lead"]["source"] == "csv: event sign-up sheet" and detail["timeline"]
    h.call("DELETE", f"/v1/leads/{lead['id']}")
    h.call("GET", f"/v1/leads/{lead['id']}", expect=404)


def test_tenant_isolation_and_auth(h):
    camp = h.campaign(start=False)
    other = h.login("other@other.test")
    for path in ("", "/stats", "/leads", "/preview", "/activity", "/drafts"):
        h.call("GET", f"/v1/campaigns/{camp['id']}{path}", http=other, expect=404)
    h.call("POST", f"/v1/campaigns/{camp['id']}/control/stop", http=other, expect=404)
    assert requests.get(h.url + "/v1/campaigns").status_code == 401


def test_login_lockout_and_signup_closed(tmp_path):
    h = Harness(tmp_path / "x.db")
    bad = {"email": "owner@acme.test", "password": "wrong-password-x"}
    codes = [requests.post(h.url + "/v1/auth/login", json=bad).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]
    object.__setattr__(h.ctx.settings, "allow_signup", False)
    r = requests.post(h.url + "/v1/auth/register", json={"email": "n@n.test", "password": PASSWORD})
    assert r.status_code == 403
    h.close()


# ---- queue reliability

def test_lease_recovery_fencing_and_dead_letter(h):
    h.campaign()
    worker.tick(h.ctx)
    first = q.claim(h.db, "discover", "crashed", h.clock(), 120)
    assert q.claim(h.db, "discover", "w2", h.clock(), 120) is None
    h.clock.now += 200
    assert q.recover_expired(h.db, h.clock(), 5) == 1
    second = q.claim(h.db, "discover", "w2", h.clock(), 120)
    with pytest.raises(q.LeaseLost):
        pipeline.discover(h.ctx, first)
    for _ in range(4):
        q.fail(h.db, second, "boom", h.clock(), 5)
        h.clock.now += 4000
        second = q.claim(h.db, "discover", "w2", h.clock(), 120)
        if second is None:
            break
    assert h.db.scalar("SELECT status FROM jobs WHERE id=?", first["id"]) == "dead"


def test_crash_after_reservation_never_double_sends_over_smtp(h):
    h.campaign()
    h.drain(queues=[n for n in QUEUES if n != "send"])
    real = h.ctx.providers.sender

    class Crash(BaseException):
        pass

    class DiesOnce:
        supports_idempotency = False
        handed = []

        def send(self, mail):
            DiesOnce.handed.append(mail.recipient)
            real.send(mail)
            if len(DiesOnce.handed) == 1:
                raise Crash()          # accepted by the provider, never recorded

    h.ctx.providers.sender = DiesOnce()
    with pytest.raises(Crash):
        worker.run_one(h.ctx, "send", "w1")
    h.clock.now += 200
    q.recover_expired(h.db, h.clock(), 5)
    h.drain()
    assert len(DiesOnce.handed) == len(set(DiesOnce.handed)) == 3
    assert h.db.scalar("SELECT COUNT(*) FROM sends WHERE status='unknown'") == 1
    assert h.db.scalar("SELECT COUNT(*) FROM activities WHERE action='send.needs_review'") == 1


def test_transient_send_error_retries_once_delivered(h):
    h.campaign(target_count=1)
    h.drain(queues=[n for n in QUEUES if n != "send"])
    real = h.ctx.providers.sender

    class Flaky:
        supports_idempotency = False
        calls = 0

        def send(self, mail):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise providers.ProviderError("HTTP 503")
            real.send(mail)

    h.ctx.providers.sender = Flaky()
    h.drain()
    h.clock.now += 100
    h.drain()
    assert Flaky.calls == 2 and len(h.outbox()) == 1


# ---- recovery and privacy regressions

def test_opt_out_still_works_after_lead_deleted(h):
    h.campaign()
    h.drain()
    mail = h.outbox()[0]
    link = mail["body"].split("Unsubscribe: ")[1].strip().replace("http://localhost:8080", h.url)
    lead = h.db.one("SELECT id,email FROM leads WHERE email=?", mail["recipient"])
    h.call("DELETE", f"/v1/leads/{lead['id']}")
    assert requests.post(link).status_code == 200
    tenant = h.db.scalar("SELECT id FROM tenants")
    assert pipeline.is_suppressed(h.db.conn, tenant, lead["email"])


def test_edit_regenerates_drafts_awaiting_review(h):
    camp = h.campaign(approval_policy="review_each")
    h.drain()
    h.control(camp, "pause")
    new = h.config(approval_policy="review_each", objective="A new objective")
    camp = h.call("PUT", f"/v1/campaigns/{camp['id']}", json=new)
    h.approve(camp)
    h.control(camp, "start")
    h.drain()
    for d in h.call("GET", f"/v1/campaigns/{camp['id']}/drafts")["items"]:
        h.call("POST", f"/v1/drafts/{d['id']}/approve")
    h.drain()
    assert len(h.outbox()) == 3


@pytest.mark.parametrize("outcome,messages", [("delivered", 0), ("not_delivered", 1)])
def test_resolving_an_unknown_send(h, outcome, messages):
    camp = h.campaign(target_count=1)
    h.drain(queues=[n for n in QUEUES if n != "send"])
    real = h.ctx.providers.sender

    class Ambiguous:
        supports_idempotency = False

        def send(self, mail):
            raise providers.AmbiguousSend("timeout")

    h.ctx.providers.sender = Ambiguous()
    h.drain()
    assert h.stats(camp)["counts"]["needs_review_sends"] == 1
    assert h.call("POST", f"/v1/campaigns/{camp['id']}/retry-dead")["retried"] == 0
    h.ctx.providers.sender = real
    lead = h.db.scalar("SELECT lead_id FROM sends")
    h.call("POST", f"/v1/leads/{lead}/send/{outcome}")
    h.drain()
    assert len(h.outbox()) == messages
    assert h.stats(camp)["counts"]["contacted"] == 1


@pytest.mark.parametrize("error,expected", [
    (smtplib.SMTPAuthenticationError(535, b"no"), providers.ProviderError),
    (smtplib.SMTPRecipientsRefused({"a@b.co": (550, b"no")}), providers.Rejected),
    (smtplib.SMTPServerDisconnected(), providers.AmbiguousSend)])
def test_smtp_error_classification(monkeypatch, error, expected):
    class Fake:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, **k): pass
        def login(self, *a):
            if isinstance(error, smtplib.SMTPAuthenticationError):
                raise error
        def send_message(self, m): raise error

    monkeypatch.setattr(smtplib, "SMTP", Fake)
    mail = providers.Mail("<1@acme.com>", "S", "s@acme.com", "a@b.co", "Hi", "Body")
    with pytest.raises(expected):
        providers.SmtpSender("h", 587, "u", "p").send(mail)
