# Galaxy Autopilot AI

Approve a campaign once, start Autopilot, and a server works through discovery, verification,
personalization, sending and follow-ups. See `docs/ARCHITECTURE.md` and `docs/API.md`.

**Status: working first version, not production-ready.** The backend is tested in test mode.
The Android UI has never been compiled. No live vendor has been exercised.

## Run the backend (test mode: synthetic data, nothing is emailed)

    cd backend
    python -m venv .venv && . .venv/bin/activate
    pip install -r requirements-dev.txt
    export AUTOPILOT_SECRET=$(python -c "import secrets;print(secrets.token_hex(32))")
    export DEMO_PASSWORD='choose-12-or-more-chars'
    python -m autopilot seed-demo      # demo@autopilot-demo.test, one [DEMO] draft campaign
    python -m autopilot dev            # API on 127.0.0.1:8080 plus a worker

## Build the Android app
Open `android/` in Android Studio (JDK 17+, SDK 36), or run `./gradlew :app:assembleDebug`.
The debug build reaches a backend on your computer at `http://10.0.2.2:8080` from the emulator.
A real phone needs an HTTPS address. Dependency versions are pinned but have not been resolved
or built yet, so expect to adjust them on the first build.

## Tests
    cd backend && python -m pytest -q                       # backend unit + HTTP integration
    cd android && ./gradlew :core:test                      # pure Kotlin rules
    cd android && ./gradlew :app:connectedDebugAndroidTest  # Compose UI tests (needs a device)

`.github/workflows/ci.yml` runs the backend and core tests, builds a debug APK and runs lint.

## Deploy
1. `cp .env.example .env` and fill it in.
2. `docker compose up -d --build`
3. Put a TLS reverse proxy in front. It must not log `/u/...` paths, and should rate-limit
   `/v1/auth/*` and `/u/*`.
4. Register the first account immediately; further sign-ups stay closed by default.

## Going live
Set `AUTOPILOT_MODE=live`. Required: public HTTPS URL, SMTP, verifier URL. Follow-ups are held
until `AUTOPILOT_REPLY_DETECTION=webhook` and you have actually connected replies and bounces to
the callback. Test with your own addresses first. Start live mode on a new database.
Set up SPF, DKIM and DMARC for the sending domain, and confirm your mail provider permits this
kind of outreach: many prohibit unsolicited email.

## Integrations
| Area | Implemented | Needs from you |
|---|---|---|
| CSV lead import | yes, real | your authorised data |
| Lead database vendor / web discovery | no | a `LeadSource` adapter |
| Enrichment | demo only | an `Enricher` adapter |
| Email finder, verifier | generic HTTP adapter, untested against a vendor | endpoint and key, likely a shim |
| Research | CSV `company_focus` / `recent_news` columns; demo | a `Researcher` adapter for more |
| Personalization | template (default); Anthropic API adapter, never called | key and model |
| Sending | SMTP (error handling tested with a fake); local test outbox | SMTP account |
| Replies, bounces | signed generic webhook, manual "Mark as replied" | a translator from your provider |

## Operate
- Health: `/healthz` shows `worker_online`. Metrics: `/metrics` with the metrics token.
  Alert on dead jobs, `unknown` sends and oldest-due-job age.
- Backup: `python -m autopilot backup /safe/place.db` (safe while running). Restore by stopping
  both services and replacing the database file. A restore can forget sends and opt-outs made
  after the backup: keep campaigns paused until you have reconciled them with your provider.
- Migrations in `autopilot/migrations` apply automatically. Back up before upgrading.
- Protect the database volume with disk encryption; the application does not encrypt it.

## Privacy and outreach duties
This is not legal advice. You are responsible for your lawful basis and for the rules where you
and your recipients are (for example GDPR/PECR, CAN-SPAM, CASL, India's DPDP Act). The software
records source and collection time, adds sender identity, postal address and unsubscribe to every
message, keeps suppressions, deletes lead data on request, and purges finished campaigns after
`AUTOPILOT_RETENTION_DAYS`. Backups keep old data until you delete them.

## Decisions made for you
No providers, hosting or jurisdiction were specified: Python/Starlette, SQLite queues, single-host
Docker Compose, SMTP, generic HTTP vendor contracts, 180-day retention.

## Known limitations
- SQLite suits one host and modest volume. Scaling out means porting to PostgreSQL.
- API handlers do database work on the event loop: fine for a few users, not for heavy traffic.
- Provider credentials and rate limits are server-wide, not per tenant. Run one organisation per server.
- No password reset, MFA, user invitations or roles.
- No global cap per sender address across campaigns.
- A bounce after a campaign is COMPLETED does not restart discovery.
- The app has no offline disk cache, pushes no notifications, and takes CSV as pasted text.
- Industry and region filters need exact (case-insensitive) matches.
