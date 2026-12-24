# API

JSON. Authenticate with `Authorization: Bearer <token>` (12 h). Errors: `{"error":{"code","message"}}`.

| Method and path | Purpose |
|---|---|
| POST `/v1/auth/register`, `/login`, `/logout` | `{email,password}`; password 12+ characters |
| GET, POST `/v1/campaigns` | list, create (body: `CampaignConfig` in `domain.py`) |
| GET, PUT `/v1/campaigns/{id}` | read, edit (clears approval) |
| GET `.../preview` | rendered sequence, policy, warnings, `hash` |
| POST `.../approve` | `{hash,confirm:true}` |
| POST `.../control/{start,pause,resume,stop}` | repeating a control is harmless |
| GET `.../stats`, `.../leads?offset=`, `.../activity?offset=`, `.../drafts` | monitoring |
| POST `.../import` | `{csv,source_note,authorized:true}` |
| POST `.../retry-dead` | requeue dead-lettered jobs |
| POST `/v1/drafts/{id}/{approve,reject}` | per-message review |
| GET, DELETE `/v1/leads/{id}` | detail with provenance; erase |
| POST `/v1/leads/{id}/replied` | cancel follow-ups |
| POST `/v1/leads/{id}/send/{delivered,not_delivered}` | resolve an unknown send |
| GET, POST `/v1/suppressions` | `{value}` = email or domain |
| GET `/v1/integrations` | configuration status |
| GET `/healthz`; GET `/metrics` (metrics token) | operations |
| GET, POST `/u/{token}` | unsubscribe (GET asks, POST acts; RFC 8058) |

## Mail callback: POST `/v1/webhooks/mail`
Headers `x-timestamp` (unix seconds, within 5 minutes) and `x-signature` =
hex HMAC-SHA256(secret, timestamp + "." + raw body).
Body `{"id":"unique-event-id","type":"replied|hard_bounce|unsubscribed|complaint|delivered",
"message_id":"<Message-ID of the sent mail>"}`. Duplicates are ignored; order does not matter.
Vendors have their own formats, so you need a small translator that emits this one.

## Vendor adapter contracts (Bearer key)
- Verifier: POST `{"email"}` returns `{"status":"valid|invalid|risky|unknown"}`. Only `valid` is sent.
- Finder: POST `{"first_name","last_name","domain"}` returns `{"email":string|null}`.
