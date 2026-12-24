"""State machines, campaign configuration and normalization. No I/O."""
import hashlib
import json
import re
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

QUEUES = ("discover", "extract", "dedupe", "enrich", "find_email", "verify",
          "research", "personalize", "send")

# Campaign control: action -> (allowed source states, resulting state)
CONTROLS = {
    "start": ({"APPROVED"}, "RUNNING"),
    "pause": ({"RUNNING"}, "PAUSED"),
    "resume": ({"PAUSED"}, "RUNNING"),
    "stop": ({"DRAFT", "APPROVED", "RUNNING", "PAUSED"}, "STOPPED"),
}

PIPELINE = ["DISCOVERED", "EXTRACTED", "DEDUPED", "ENRICHED", "EMAIL_FOUND",
            "VERIFIED", "RESEARCHED", "READY", "CONTACTED", "SEQUENCE_DONE"]
EXCLUDED = {"DUPLICATE", "UNQUALIFIED", "NO_EMAIL", "UNVERIFIED", "REJECTED", "FAILED"}
OPTED_OUT = {"REPLIED", "BOUNCED", "UNSUBSCRIBED", "SUPPRESSED"}
TERMINAL = EXCLUDED | OPTED_OUT | {"SEQUENCE_DONE"}

TRANSITIONS = {
    "DISCOVERED": {"EXTRACTED"},
    "EXTRACTED": {"DEDUPED"},
    "DEDUPED": {"ENRICHED"},
    "ENRICHED": {"EMAIL_FOUND"},
    "EMAIL_FOUND": {"VERIFIED"},
    "VERIFIED": {"RESEARCHED"},
    "RESEARCHED": {"AWAITING_REVIEW", "READY"},
    "AWAITING_REVIEW": {"READY", "RESEARCHED"},
    "READY": {"CONTACTED", "RESEARCHED"},
    "CONTACTED": {"SEQUENCE_DONE"},
    "SEQUENCE_DONE": set(),
}


def can_transition(old: str, new: str) -> bool:
    if old in EXCLUDED or old in OPTED_OUT:
        # A later opt-out/bounce/reply may still make the record more restrictive.
        return old in OPTED_OUT and new in OPTED_OUT
    if new in EXCLUDED or new in OPTED_OUT:
        return True
    return new in TRANSITIONS.get(old, set())


EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]{1,64}@[a-z0-9\-]+(\.[a-z0-9\-]+)+$")


def normalize_email(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip().lower()
    if not EMAIL_RE.match(value):
        return None
    local, domain = value.split("@")
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}" if local else None


def normalize_domain(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip().lower()
    value = re.sub(r"^[a-z]+://", "", value).split("/")[0].split("?")[0].split(":")[0]
    value = value.removeprefix("www.").rstrip(".")
    return value if re.match(r"^[a-z0-9\-]+(\.[a-z0-9\-]+)+$", value) else None


def person_key(first, last, domain, company) -> str | None:
    org = normalize_domain(domain) or re.sub(r"[^a-z0-9]", "", (company or "").lower())
    name = re.sub(r"[^\w]", "", f"{first or ''}{last or ''}".lower())
    return f"{name}|{org}" if name and org else None


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=3, max_length=150)
    body: str = Field(min_length=20, max_length=5000)
    delay_days: float = Field(default=0, ge=0, le=60)

    @field_validator("subject", "body")
    @classmethod
    def known_placeholders(cls, v):
        allowed = {"first_name", "company", "opening_line", "sender_name"}
        unknown = set(re.findall(r"\{([^{}]*)\}", v)) - allowed
        if unknown:
            raise ValueError(f"unknown placeholders: {sorted(unknown)}")
        return v

    @field_validator("subject")
    @classmethod
    def single_line(cls, v):
        if "\r" in v or "\n" in v:
            raise ValueError("subject must be a single line")
        return v


class CampaignConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    objective: str = Field(min_length=3, max_length=500)
    audience: str = Field(min_length=3, max_length=500)
    target_count: int = Field(ge=1, le=10000)
    sources: list[Literal["demo", "csv"]] = Field(min_length=1)
    industries: list[str] = Field(default_factory=list, max_length=20)
    regions: list[str] = Field(default_factory=list, max_length=20)
    sender_name: str = Field(min_length=1, max_length=100)
    sender_email: str
    postal_address: str = Field(min_length=10, max_length=300)
    tone: Literal["formal", "friendly", "direct"] = "friendly"
    personalizer: Literal["template", "llm"] = "template"
    approval_policy: Literal["approved_template", "review_each"] = "approved_template"
    steps: list[Step] = Field(min_length=1, max_length=5)
    timezone: str = "UTC"
    window_start_hour: int = Field(default=9, ge=0, le=23)
    window_end_hour: int = Field(default=17, ge=1, le=24)
    weekdays: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4], min_length=1)
    daily_cap: int = Field(default=25, ge=1, le=2000)
    per_domain_daily_cap: int = Field(default=3, ge=1, le=100)
    discovery_interval_minutes: int = Field(default=60, ge=1, le=10080)
    discovery_batch: int = Field(default=25, ge=1, le=500)

    @field_validator("sender_email")
    @classmethod
    def sender_valid(cls, v):
        if normalize_email(v) is None:
            raise ValueError("invalid sender email")
        return v.strip()

    @field_validator("sender_name")
    @classmethod
    def sender_single_line(cls, v):
        if "\r" in v or "\n" in v:
            raise ValueError("sender name must be a single line")
        return v

    @field_validator("timezone")
    @classmethod
    def tz_valid(cls, v):
        try:
            ZoneInfo(v)
        except Exception:
            raise ValueError("unknown IANA timezone")
        return v

    @model_validator(mode="after")
    def consistent(self):
        if self.window_end_hour <= self.window_start_hour:
            raise ValueError("sending window end must be after start")
        if any(d not in range(7) for d in self.weekdays):
            raise ValueError("weekdays are 0 (Monday) to 6 (Sunday)")
        if self.personalizer == "llm" and self.approval_policy != "review_each":
            raise ValueError("LLM-written text requires approval_policy 'review_each'")
        if any(s.delay_days <= 0 for s in self.steps[1:]):
            raise ValueError("every follow-up needs delay_days greater than 0")
        return self

    def approval_hash(self) -> str:
        return sha256(json.dumps(self.model_dump(), sort_keys=True))
