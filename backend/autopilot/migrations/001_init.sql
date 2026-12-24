CREATE TABLE tenants (id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE users (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id),
  email TEXT NOT NULL UNIQUE, pw_hash TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE sessions (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
  tenant_id TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE login_failures (email TEXT NOT NULL, at REAL NOT NULL);

CREATE TABLE campaigns (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id),
  name TEXT NOT NULL, config TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'DRAFT'
    CHECK (state IN ('DRAFT','APPROVED','RUNNING','PAUSED','STOPPED','COMPLETED')),
  approved_hash TEXT, approved_by TEXT, approved_at REAL,
  next_discovery_at REAL NOT NULL DEFAULT 0,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE source_cursors (
  campaign_id TEXT NOT NULL REFERENCES campaigns(id), source TEXT NOT NULL,
  cursor TEXT NOT NULL, PRIMARY KEY (campaign_id, source));
CREATE TABLE import_rows (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL,
  campaign_id TEXT NOT NULL REFERENCES campaigns(id),
  data TEXT NOT NULL, source_note TEXT NOT NULL, imported_at REAL NOT NULL);

CREATE TABLE leads (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, campaign_id TEXT NOT NULL REFERENCES campaigns(id),
  state TEXT NOT NULL, reason TEXT, external_key TEXT NOT NULL,
  raw TEXT, first_name TEXT, last_name TEXT, company TEXT, domain TEXT,
  title TEXT, industry TEXT, region TEXT, email TEXT, dedupe_key TEXT,
  source TEXT NOT NULL, source_url TEXT, collected_at REAL NOT NULL,
  qualified_at REAL, verified_at REAL, contacted_at REAL, replied_at REAL, bounced_at REAL,
  updated_at REAL NOT NULL,
  UNIQUE (campaign_id, external_key));
CREATE UNIQUE INDEX leads_dedupe ON leads(campaign_id, dedupe_key) WHERE dedupe_key IS NOT NULL;
CREATE INDEX leads_tenant ON leads(tenant_id, campaign_id, state);

CREATE TABLE facts (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, lead_id TEXT NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, value TEXT NOT NULL, source TEXT NOT NULL, source_url TEXT,
  collected_at REAL NOT NULL, UNIQUE (lead_id, kind, value));

CREATE TABLE drafts (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, lead_id TEXT NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
  step INTEGER NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
  config_hash TEXT NOT NULL, fact_ids TEXT NOT NULL, generator TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('awaiting_review','ready','rejected')),
  created_at REAL NOT NULL, UNIQUE (lead_id, step));

CREATE TABLE sends (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
  lead_id TEXT REFERENCES leads(id) ON DELETE SET NULL, step INTEGER NOT NULL,
  message_id TEXT NOT NULL UNIQUE, recipient_domain TEXT NOT NULL, email_hash TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('sending','accepted','failed','unknown')),
  reserved_at REAL NOT NULL, sent_at REAL, error TEXT,
  UNIQUE (lead_id, step));
CREATE INDEX sends_caps ON sends(campaign_id, reserved_at);

-- One initial outreach per address per tenant, across all campaigns. Stores a hash only.
CREATE TABLE contact_history (
  tenant_id TEXT NOT NULL, email_hash TEXT NOT NULL, lead_id TEXT NOT NULL,
  at REAL NOT NULL, PRIMARY KEY (tenant_id, email_hash));
CREATE TABLE suppressions (
  tenant_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('email','domain','hash')),
  value TEXT NOT NULL, reason TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY (tenant_id, kind, value));

CREATE TABLE jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL,
  campaign_id TEXT NOT NULL REFERENCES campaigns(id), queue TEXT NOT NULL,
  lead_id TEXT, step INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','leased','done','dead','cancelled')),
  run_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT, lease_until REAL, dedupe_key TEXT NOT NULL UNIQUE,
  last_error TEXT, created_at REAL NOT NULL);
CREATE INDEX jobs_claim ON jobs(queue, status, run_at);

CREATE TABLE activities (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL, campaign_id TEXT,
  lead_id TEXT, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT, at REAL NOT NULL);
CREATE INDEX activities_idx ON activities(tenant_id, campaign_id, id);

CREATE TABLE webhook_events (event_id TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE test_outbox (
  message_id TEXT PRIMARY KEY, recipient TEXT NOT NULL, subject TEXT NOT NULL,
  body TEXT NOT NULL, headers TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE rate_windows (name TEXT NOT NULL, window INTEGER NOT NULL, count INTEGER NOT NULL,
  PRIMARY KEY (name, window));
CREATE TABLE worker_heartbeats (worker_id TEXT PRIMARY KEY, at REAL NOT NULL);
