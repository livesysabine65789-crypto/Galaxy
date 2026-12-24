# Architecture

    Android (Compose) --HTTPS, bearer token--> API (Starlette) --+
    mail provider callbacks / unsubscribe ------^                |
                                                         SQLite (WAL): data + queues
                                                                 |
                             worker processes (threads) + scheduler --> provider adapters

- `android/app` UI and HTTP; `android/core` pure rules. No automation runs on the phone.
- `backend/autopilot`: `domain` (rules), `pipeline` (stages), `queue`, `providers`, `api`, `worker`.
- Queues live in the same database as the data. A state change and the next job commit in one
  transaction, so no separate outbox or broker is needed.

## Lead states

    DISCOVERED -> EXTRACTED -> DEDUPED -> ENRICHED -> EMAIL_FOUND -> VERIFIED -> RESEARCHED
      -> [AWAITING_REVIEW] -> READY -> CONTACTED -> SEQUENCE_DONE
    Exclusions: DUPLICATE, UNQUALIFIED, NO_EMAIL, UNVERIFIED, REJECTED, FAILED
    Opt-outs:   REPLIED, BOUNCED, UNSUBSCRIBED, SUPPRESSED (cancel every pending job)

Each arrow is its own queue (`extract` ... `send`), so one lead can reach sending while others
are still being discovered.

## Campaign states

    DRAFT --approve--> APPROVED --start--> RUNNING <--pause/resume--> PAUSED
    any active --stop--> STOPPED (final)     RUNNING --target met--> COMPLETED (final)
    editing DRAFT/APPROVED/PAUSED --> DRAFT, approval cleared

**Target**: leads whose first email was accepted by the provider and has not hard-bounced.
When there is nothing new to find, a RUNNING campaign re-checks its sources at the set interval.

## Approval policy
The approval stores a hash of the whole configuration. A draft records the hash it was made under
and the send gate requires them to match.
- `approved_template`: the approved text is sent with placeholders filled from sourced data.
  The only lead-specific sentence quotes a stored fact, or is a neutral fallback.
- `review_each` (mandatory for the LLM writer): every message waits for a person.

## Delivery guarantees
- Jobs: at least once, with leases, fencing (a stale worker's result is discarded), exponential
  backoff, dead-letter, and crash recovery. Deferrals (caps, windows) do not use up attempts.
- Email: at most once over SMTP. The send is reserved before the provider call. If the outcome is
  uncertain (crash or dropped connection) it is marked `unknown` and waits for a person.
- Stop/pause: serialized against the send reservation and re-checked just before handover. A
  message already being handed to the provider cannot be recalled.
- Caps are rolling 24-hour windows: per campaign, and per recipient domain across the tenant.
