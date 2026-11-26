from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, loaded from environment variables.

    ``DATABASE_URL`` intentionally has no default: a missing value must fail
    at startup instead of silently pointing at some local database.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # MODEL_* environment variables map onto the model_* fields below;
        # pydantic otherwise reserves the ``model_`` prefix for its own API.
        protected_namespaces=(),
    )

    database_url: str
    redis_url: str = "redis://localhost:6379/0"
    model_base_url: str | None = None
    model_name: str | None = None
    model_api_key: str | None = None
    #: Optional token prices (per 1M tokens, in ``model_price_currency``) used
    #: only to show an estimated spend in the console. Unset means no estimate.
    model_input_price_per_m: float | None = None
    model_output_price_per_m: float | None = None
    model_price_currency: str = "USD"
    #: Optional OpenAI-compatible embedding endpoint for memory retrieval.
    #: Both base URL and model must be set to enable it; empty means the
    #: lexical fallback is used (see :mod:`app.embeddings`).
    embedding_base_url: str | None = None
    embedding_model: str | None = None
    embedding_api_key: str | None = None
    #: Meta gateway credentials (WhatsApp Cloud API / Messenger). Each platform
    #: needs an app secret for webhook signature checks, a verify token for the
    #: GET handshake, an access token to send, and the user/source that inbound
    #: messages belong to. Unset means that platform's webhook answers 404.
    whatsapp_app_secret: str | None = None
    whatsapp_verify_token: str | None = None
    whatsapp_phone_number_id: str | None = None
    whatsapp_access_token: str | None = None
    whatsapp_user_id: int | None = None
    whatsapp_source_id: int | None = None
    facebook_app_secret: str | None = None
    facebook_verify_token: str | None = None
    facebook_page_access_token: str | None = None
    facebook_user_id: int | None = None
    facebook_source_id: int | None = None
    #: Telegram Bot API. ``telegram_secret_token`` is what Telegram echoes in
    #: X-Telegram-Bot-Api-Secret-Token; it is the webhook's only authentication.
    telegram_bot_token: str | None = None
    telegram_secret_token: str | None = None
    telegram_user_id: int | None = None
    telegram_source_id: int | None = None
    #: Optional OCR sidecar (see app/ocr.py): base URL of a local service that
    #: answers POST /ocr with {"text": ...}. Empty disables image messages.
    ocr_base_url: str | None = None
    #: Optional speech-to-text sidecar (see app/asr.py): answers POST /asr.
    #: Empty disables voice messages.
    asr_base_url: str | None = None
    #: Comma-separated browser origins allowed to call the API cross-origin.
    #: Empty by default: the frontend is served same-origin, so CORS is off.
    #: V1 has no auth and ids are enumerable, so this must stay empty unless
    #: a separate static dev server is needed — never for a public deployment.
    allowed_origins: str = ""
    #: S3-compatible object storage for media originals. All four must be set
    #: to enable; unset keeps media as OCR/ASR text only, as before.
    media_endpoint: str | None = None
    media_bucket: str | None = None
    media_access_key: str | None = None
    media_secret_key: str | None = None
    media_region: str | None = None
    #: Signs the login cookie. Unset means login is refused rather than
    #: signed with an empty key; set a random 32+ char value in .env.
    auth_secret: str | None = None
    #: Daily digest: one message a day summarising the day's new events and
    #: pending memory proposals, sent over Telegram. Off unless enabled AND a
    #: chat id is set, so a deployment without it behaves exactly as before.
    digest_enabled: bool = False
    #: Local hour (0-23) after which the day's digest may be sent.
    digest_hour: int = 21
    #: Nightly memory tidy-up: reads the day's conversations per contact and
    #: files review candidates. Off by default; no chat id needed, nothing is
    #: ever remembered without review.
    tidy_enabled: bool = False
    #: Local hour (0-23) after which the day's tidy may run. Later than the
    #: digest on purpose: the digest should summarise a finished day.
    tidy_hour: int = 23
    #: Which account to tidy. Unset means every account (single-user default).
    tidy_user_id: int | None = None
    #: Automatic replying. Off by default: this is the only feature that sends
    #: messages in the user's name, and a wrong send cannot be recalled. Even
    #: when on, a contact must separately be set to level 1 (draft) or 2 (send).
    auto_reply_enabled: bool = False
    #: Sends allowed per user in any rolling hour; beyond this the reply is
    #: held as a draft. Counts rows in ``outbound_messages``, so a restart does
    #: not reset it.
    auto_reply_hourly_cap: int = 5
    #: Local-time window in which nothing is sent automatically. start == end
    #: disables quiet hours; the window may wrap past midnight.
    auto_reply_quiet_start: int = 22
    auto_reply_quiet_end: int = 8
    #: Encrypts channel credentials stored in the database. A Fernet key
    #: (32 url-safe base64 bytes); comma-separate to rotate (new,old). Unset
    #: means the channels API refuses to store anything, which is the right
    #: default for a deployment that keeps its tokens in .env.
    credential_key: str | None = None
    #: Whether a group chat message is analysed. Off by default: a room is
    #: many people, memory scoping is per person, and analysing one costs a
    #: model call to produce a summary that cannot be filed to anyone. The
    #: message is still stored so the operator can read it.
    ingest_group_messages: bool = False
    #: Video reading sidecar. Unset means videos are stored and described but
    #: never parsed — frame extraction saturates a small box's cores, so it is
    #: a separate switch an operator turns on deliberately.
    video_base_url: str | None = None
    #: IANA timezone the hour and "today" are computed in.
    digest_timezone: str = "Asia/Shanghai"
    #: Telegram chat that receives the digest (the bot token is the gateway's).
    digest_chat_id: str | None = None
    #: Instant notice for each inbound gateway message. Off by default; needs
    #: notify_enabled and notify_chat_id. Quiet hours are a local-time window
    #: [start, end) that may wrap past midnight (23 → 8); start == end means
    #: no quiet hours at all.
    notify_enabled: bool = False
    notify_chat_id: str | None = None
    notify_timezone: str = "Asia/Shanghai"
    notify_quiet_start: int = 23
    notify_quiet_end: int = 8
    #: Which account the single Telegram chat belongs to. When set, digests
    #: and notices are sent only for that account — with several accounts on
    #: one deployment, an unfiltered digest would put everyone's messages in
    #: one person's chat. Unset keeps the single-user behaviour (all accounts).
    digest_user_id: int | None = None
    notify_user_id: int | None = None

    #: Lines like ``WHATSAPP_USER_ID=`` in .env mean "not set"; without this,
    #: pydantic tries to parse the empty string as a number and the app does
    #: not start at all. Same for the optional price fields.
    _BLANK_MEANS_UNSET = (
        "whatsapp_user_id",
        "whatsapp_source_id",
        "facebook_user_id",
        "facebook_source_id",
        "telegram_user_id",
        "telegram_source_id",
        "digest_user_id",
        "tidy_user_id",
        "notify_user_id",
        "model_input_price_per_m",
        "model_output_price_per_m",
    )

    @field_validator(*_BLANK_MEANS_UNSET, mode="before")
    @classmethod
    def _blank_is_none(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value


settings = Settings()
