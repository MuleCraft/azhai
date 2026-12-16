"""Runtime settings, read from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    # Public base URL Twilio reaches us on, e.g. https://azhai.example.com
    public_base_url: str = field(default_factory=lambda: os.getenv("PUBLIC_BASE_URL", "http://localhost:8000"))
    twilio_auth_token: str = field(default_factory=lambda: os.getenv("TWILIO_AUTH_TOKEN", ""))
    # Dev/test only. Never enable in production.
    skip_signature: bool = field(default_factory=lambda: os.getenv("AZHAI_SKIP_SIGNATURE") == "1")

    # One pack, or several comma-separated: then callers get a language + service menu (US-6).
    pack: str = field(default_factory=lambda: os.getenv("AZHAI_PACK", "water_can"))
    menu_languages: str = field(default_factory=lambda: os.getenv("AZHAI_MENU_LANGUAGES", "ta-IN,en-IN"))
    # The name the AI assistant gives itself at the start of a call ("I'm Azhai, an AI assistant").
    # Empty: Azhai, said the right way in each language.
    assistant_name: str = field(default_factory=lambda: os.getenv("AZHAI_ASSISTANT_NAME", ""))
    # Speech recognition per language, to compare on real calls: "en-IN=Deepgram" or "en-IN=Google:telephony".
    stt_override: str = field(default_factory=lambda: os.getenv("AZHAI_STT", ""))
    # Text-to-speech voice per language: "ta-IN=ta-IN-Chirp3-HD-Charon"; "ta-IN=" = the provider's default voice.
    voice_override: str = field(default_factory=lambda: os.getenv("AZHAI_VOICES", ""))
    # LOCAL TESTING ONLY: log what speech recognition heard. It puts names and addresses in the log,
    # so it is off by default and must never be on for real customers (CLAUDE.md: no PII in logs).
    debug_transcripts: bool = field(default_factory=lambda: os.getenv("AZHAI_DEBUG_TRANSCRIPTS") == "1")
    default_locale: str = field(default_factory=lambda: os.getenv("AZHAI_DEFAULT_LOCALE", "en-IN"))
    tenant_id: str = field(default_factory=lambda: os.getenv("AZHAI_TENANT", "default"))

    # BYO LLM: any OpenAI-compatible endpoint (OpenAI, Ollama, vLLM, gateways).
    # With no key/base URL set, an echo LLM is used so the call path runs offline.
    llm_base_url: str = field(default_factory=lambda: os.getenv("LLM_BASE_URL", ""))
    llm_api_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", ""))

    stt_provider: str = field(default_factory=lambda: os.getenv("STT_PROVIDER", "Deepgram"))
    tts_provider: str = field(default_factory=lambda: os.getenv("TTS_PROVIDER", "Google"))

    # Storage (US-4). Empty = use the pack's binding. "memory" = local dev only, no Google needed.
    storage_override: str = field(default_factory=lambda: os.getenv("AZHAI_STORAGE", ""))
    google_sheet_id: str = field(default_factory=lambda: os.getenv("GOOGLE_SHEET_ID", ""))
    # Path to a service-account JSON file, or the JSON itself.
    google_service_account: str = field(default_factory=lambda: os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", ""))

    # Postgres (slot packs: doctor, car service). Supabase: use the pooler connection string.
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", ""))

    # SMS confirmation (US-5). With SMS_ENABLED=0 the SMS text is only logged.
    twilio_account_sid: str = field(default_factory=lambda: os.getenv("TWILIO_ACCOUNT_SID", ""))
    twilio_phone_number: str = field(default_factory=lambda: os.getenv("TWILIO_PHONE_NUMBER", ""))
    sms_enabled: bool = field(default_factory=lambda: os.getenv("SMS_ENABLED") == "1")
    # Outbound AI calls (a pack's rebook follow-up after the shop cancels a booking). 0 = only logged, never placed.
    calls_enabled: bool = field(default_factory=lambda: os.getenv("CALLS_ENABLED") == "1")
    # New-request alerts to the shop/clinic: "water_can=+9198...,doctor=+9197...,*=+9196...".
    owner_phones: str = field(default_factory=lambda: os.getenv("AZHAI_OWNER_PHONES", ""))
    # LLD §11 webhook: POST each request as JSON to n8n / Make / MuleSoft / any API. "doctor=https://..,*=https://.."
    webhook_urls: str = field(default_factory=lambda: os.getenv("AZHAI_WEBHOOK_URLS", ""))
    webhook_token: str = field(default_factory=lambda: os.getenv("AZHAI_WEBHOOK_TOKEN", ""))     # Authorization: Bearer
    webhook_secret: str = field(default_factory=lambda: os.getenv("AZHAI_WEBHOOK_SECRET", ""))   # X-Azhai-Signature HMAC

    # Save names and addresses in English (Latin letters) whatever language the caller speaks,
    # so the shop can read every order. 0 keeps the caller's own script.
    store_english: bool = field(default_factory=lambda: os.getenv("AZHAI_STORE_ENGLISH", "1") != "0")

    # US-7 silence: seconds the caller has to answer after the agent finishes speaking (0 = off),
    # and how many "Are you still there?" reprompts before a polite goodbye.
    silence_seconds: float = field(default_factory=lambda: float(os.getenv("AZHAI_SILENCE_SECONDS", "10")))
    silence_reprompts: int = field(default_factory=lambda: int(os.getenv("AZHAI_SILENCE_REPROMPTS", "2")))

    # US-1 / LLD §4: per-call session state in Redis (empty = in memory, one worker only).
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", ""))
    session_ttl_seconds: int = field(default_factory=lambda: int(os.getenv("AZHAI_SESSION_TTL", "3600")))


def get_settings() -> Settings:
    return Settings()
