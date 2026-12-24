"""Environment configuration. Fails fast on unsafe or incomplete settings."""
import os
from dataclasses import dataclass


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    db_path: str = "autopilot.db"
    secret: str = ""
    public_url: str = "http://localhost:8080"
    mode: str = "test"                 # test | live
    allow_signup: bool = False         # the very first account can always be created
    webhook_secret: str = ""
    metrics_token: str = ""
    reply_detection: str = "none"      # none | webhook  (test mode always has manual/webhook)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    verifier_url: str = ""
    verifier_key: str = ""
    finder_url: str = ""
    finder_key: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    lease_seconds: int = 120
    max_attempts: int = 5
    provider_per_minute: int = 60
    workers: int = 4
    retention_days: int = 180

    def validate(self) -> "Settings":
        errors = []
        if self.mode not in ("test", "live"):
            errors.append("AUTOPILOT_MODE must be 'test' or 'live'")
        if len(self.secret) < 32:
            errors.append("AUTOPILOT_SECRET must be at least 32 characters")
        if self.reply_detection not in ("none", "webhook"):
            errors.append("AUTOPILOT_REPLY_DETECTION must be 'none' or 'webhook'")
        if self.mode == "live":
            if not self.public_url.startswith("https://"):
                errors.append("live mode requires an https AUTOPILOT_PUBLIC_URL (unsubscribe links)")
            if not self.smtp_host:
                errors.append("live mode requires AUTOPILOT_SMTP_HOST")
            if not self.verifier_url.startswith("https://"):
                errors.append("live mode requires an https AUTOPILOT_VERIFIER_URL")
            if self.reply_detection == "webhook" and len(self.webhook_secret) < 32:
                errors.append("webhook reply detection requires AUTOPILOT_WEBHOOK_SECRET (32+ chars)")
        if self.lease_seconds < 90:
            errors.append("AUTOPILOT_LEASE_SECONDS must be >= 90 (longer than provider timeouts)")
        if errors:
            raise ConfigError("; ".join(errors))
        return self

    @staticmethod
    def from_env(env=None) -> "Settings":
        env = os.environ if env is None else env
        values = {}
        for name, field in Settings.__dataclass_fields__.items():
            raw = env.get("AUTOPILOT_" + name.upper())
            if raw is None:
                continue
            if field.type in (bool, "bool"):
                values[name] = raw.strip().lower() in ("1", "true", "yes")
            elif field.type in (int, "int"):
                try:
                    values[name] = int(raw)
                except ValueError:
                    raise ConfigError(f"AUTOPILOT_{name.upper()} must be an integer")
            else:
                values[name] = raw.strip()
        return Settings(**values).validate()
