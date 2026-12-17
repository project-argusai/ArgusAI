"""Application configuration using Pydantic Settings"""
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, SecretStr, field_validator
from typing import Literal, List, Optional
from pathlib import Path
from cryptography.fernet import Fernet
import os


class Settings(BaseSettings):
    """Application settings loaded from environment variables"""

    # Database
    DATABASE_URL: str = "sqlite:///./data/app.db"

    # Database connection pool (12-Factor IV/VIII; Postgres only).
    # SQLite does not use QueuePool: its default size 5 / overflow 10 / timeout 30s
    # checkout lock wedged the single uvicorn process when many thumbnails were
    # in flight. See database.py. These knobs apply to PostgreSQL engines.
    # pool_pre_ping replaces connections dropped while idle.
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800  # seconds; recycle connections older than 30 min
    DB_POOL_PRE_PING: bool = True

    # Security
    ENCRYPTION_KEY: str  # Required - primary key used for new encryptions
    ENCRYPTION_KEY_PREVIOUS: Optional[str] = None  # Previous key (used for decryption during rotation)
    JWT_SECRET_KEY: str  # Required - no default (was previously auto-generated, which was dangerous)
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRATION_HOURS: int = 24

    # Application
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"

    # Per-statement SQL logging. Independent of DEBUG and LOG_LEVEL.
    # Off unless explicitly opted in, so production query volume does not fill
    # app logs. SQL_ECHO is the canonical name; DB_ECHO is an accepted alias.
    SQL_ECHO: bool = False
    DB_ECHO: bool = False

    # Event media roots. Unset keeps the historical backend/data directories.
    # Event deletion refuses stored paths that resolve outside these roots.
    MEDIA_THUMBNAIL_DIR: Optional[str] = None
    MEDIA_FRAMES_DIR: Optional[str] = None
    MEDIA_VIDEO_DIR: Optional[str] = None
    MEDIA_CLIPS_DIR: Optional[str] = None
    # Small face/vehicle crops for entity galleries (default backend/data/entity_crops).
    MEDIA_ENTITY_CROPS_DIR: Optional[str] = None

    # Debug Endpoints (Story P14-1.2)
    # SECURITY WARNING: Only enable for development.
    # Even when enabled, endpoints require admin role + optional DEBUG_TOKEN.
    DEBUG_ENDPOINTS_ENABLED: bool = False
    DEBUG_TOKEN: Optional[str] = None  # Optional extra secret required for debug endpoints

    # API
    API_V1_PREFIX: str = "/api/v1"
    # Stored as string to avoid pydantic-settings JSON parsing; use cors_origins_list property
    CORS_ORIGINS: str = "http://localhost:3000,http://localhost:8000"

    @property
    def cors_origins_list(self) -> List[str]:
        """Parse CORS_ORIGINS from comma-separated string"""
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]

    @property
    def sql_echo_enabled(self) -> bool:
        """True only when SQL statement logging was explicitly opted in."""
        return bool(self.SQL_ECHO or self.DB_ECHO)

    # Session cookie flags.
    # The native install (LAN HTTPS frontend on :3000 and the Cloudflare tunnel
    # hostname) proxies /api/v1 through the frontend, so browser cookie requests
    # are same-site. Lax is the default. Set COOKIE_SAMESITE=none only when the
    # browser calls the API on a different site (requires COOKIE_SECURE=true).
    # For plain HTTP, set COOKIE_SECURE=false.
    COOKIE_SECURE: bool = True  # Set to False for HTTP-only deployments
    COOKIE_SAMESITE: str = "lax"

    # Camera Settings
    MAX_CAMERAS: int = 1  # MVP limitation
    DEFAULT_FRAME_RATE: int = 5

    # Cross-camera incident window (issue #642). Events on different cameras
    # whose detection times fall within this many seconds share one group.
    # <= 0 uses the 2 second default. Values above 30 are capped at 30.
    CORRELATION_WINDOW_SECONDS: float = 2

    @field_validator("CORRELATION_WINDOW_SECONDS", mode="before")
    @classmethod
    def blank_correlation_window(cls, v: object) -> object:
        if v is None or v == "":
            return 2
        return v

    @field_validator("CORRELATION_WINDOW_SECONDS", mode="after")
    @classmethod
    def clamp_correlation_window(cls, v: float) -> float:
        if v <= 0:
            return 2.0
        if v > 30:
            return 30.0
        return v

    # Live Streaming Settings (Story P16-2.2)
    STREAM_MAX_CONCURRENT: int = 10  # Max concurrent streams server-wide
    STREAM_DEFAULT_QUALITY: str = "medium"  # Default quality: low, medium, high
    STREAM_FRAME_BUFFER_SIZE: int = 5  # Frames to buffer for new clients
    STREAM_CONNECTION_TIMEOUT: int = 30  # Seconds before idle stream disconnects

    # Authenticated WebSocket bounds (issue #594).
    # Counts /ws notification sockets and camera WebSocket streams only.
    # HomeKit HAP sessions use a separate ffmpeg path and are not counted.
    # Per-camera default follows STREAM_MAX_CONCURRENT so it does not reject
    # a camera viewer the existing server-wide cap would still allow.
    WS_MAX_CONNECTIONS_PER_USER: int = 32
    WS_MAX_CONNECTIONS_PER_CAMERA: Optional[int] = None

    @field_validator("WS_MAX_CONNECTIONS_PER_USER", mode="after")
    @classmethod
    def validate_ws_user_limit(cls, v: int) -> int:
        if v < 1:
            raise ValueError("WS_MAX_CONNECTIONS_PER_USER must be >= 1")
        return v

    @field_validator("WS_MAX_CONNECTIONS_PER_CAMERA", mode="before")
    @classmethod
    def blank_ws_camera_limit(cls, v: object) -> object:
        if v is None or v == "":
            return None
        return v

    @field_validator("WS_MAX_CONNECTIONS_PER_CAMERA", mode="after")
    @classmethod
    def validate_ws_camera_limit(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 1:
            raise ValueError("WS_MAX_CONNECTIONS_PER_CAMERA must be >= 1")
        return v

    @property
    def ws_max_connections_per_camera(self) -> int:
        """Per-camera WebSocket cap. Unset follows the server-wide stream cap."""
        if self.WS_MAX_CONNECTIONS_PER_CAMERA is None:
            return self.STREAM_MAX_CONCURRENT
        return self.WS_MAX_CONNECTIONS_PER_CAMERA

    # Limits for untrusted backup uploads and ZIP expansion.
    # Override with environment variables of the same name (12-factor III).
    BACKUP_MAX_UPLOAD_BYTES: int = 512 * 1024 * 1024
    BACKUP_UPLOAD_TIMEOUT_SECONDS: int = 120
    BACKUP_MAX_MEMBERS: int = 10000
    BACKUP_MAX_EXPANDED_BYTES: int = 2 * 1024 * 1024 * 1024
    BACKUP_MAX_MEMBER_BYTES: int = 1024 * 1024 * 1024
    BACKUP_MAX_COMPRESSION_RATIO: int = 500

    @field_validator(
        "BACKUP_MAX_UPLOAD_BYTES",
        "BACKUP_UPLOAD_TIMEOUT_SECONDS",
        "BACKUP_MAX_MEMBERS",
        "BACKUP_MAX_EXPANDED_BYTES",
        "BACKUP_MAX_MEMBER_BYTES",
        "BACKUP_MAX_COMPRESSION_RATIO",
        mode="after",
    )
    @classmethod
    def validate_backup_limits(cls, v: int) -> int:
        """Reject limits that would disable the upload and ZIP guards."""
        if v < 1:
            raise ValueError("backup limits must be >= 1")
        return v

    # HomeKit Integration (Story P4-6.1, P4-6.2)
    HOMEKIT_ENABLED: bool = False
    HOMEKIT_PORT: int = 51826
    HOMEKIT_BRIDGE_NAME: str = "ArgusAI"
    HOMEKIT_MANUFACTURER: str = "ArgusAI"
    HOMEKIT_PERSIST_DIR: str = "data/homekit"
    HOMEKIT_PINCODE: str | None = None  # Auto-generated if not set
    HOMEKIT_MOTION_RESET_SECONDS: int = 30  # Story P4-6.2: Motion sensor reset timeout
    HOMEKIT_MAX_MOTION_DURATION: int = 300  # Story P4-6.2: Max motion duration (5 min)

    # SSL/HTTPS Configuration (Story P9-5.1)
    SSL_ENABLED: bool = False
    SSL_CERT_FILE: Optional[str] = None  # Path to SSL certificate file (PEM format)
    SSL_KEY_FILE: Optional[str] = None  # Path to SSL private key file (PEM format)
    SSL_REDIRECT_HTTP: bool = True  # Redirect HTTP to HTTPS when SSL is enabled
    SSL_MIN_VERSION: str = "TLSv1_2"  # Minimum TLS version (TLSv1_2 or TLSv1_3)
    SSL_PORT: int = 443  # HTTPS port when SSL is enabled

    @field_validator('SSL_CERT_FILE', 'SSL_KEY_FILE', mode='after')
    @classmethod
    def validate_ssl_file_paths(cls, v: Optional[str]) -> Optional[str]:
        """Validate SSL certificate file paths exist when provided."""
        if v is not None and v.strip():
            path = Path(v)
            if not path.is_absolute():
                # Relative to working directory
                path = Path.cwd() / path
            if not path.exists():
                raise ValueError(f"SSL file not found: {v}")
        return v

    @field_validator('COOKIE_SAMESITE', mode='before')
    @classmethod
    def validate_cookie_samesite(cls, v: object) -> str:
        """Accept lax, strict, or none. Cross-site browsers need none."""
        if v is None or (isinstance(v, str) and not v.strip()):
            return "lax"
        normalized = str(v).strip().lower()
        if normalized not in {"lax", "strict", "none"}:
            raise ValueError("COOKIE_SAMESITE must be lax, strict, or none")
        return normalized

    @field_validator('SSL_MIN_VERSION', mode='after')
    @classmethod
    def validate_ssl_min_version(cls, v: str) -> str:
        """Validate SSL minimum version."""
        valid_versions = ['TLSv1_2', 'TLSv1_3']
        if v not in valid_versions:
            raise ValueError(f"SSL_MIN_VERSION must be one of {valid_versions}")
        return v

    # Security key validation (Story for Phase A - Issue #421)
    @field_validator('MCP_PUBLIC_BASE_URL', mode='after')
    @classmethod
    def validate_mcp_public_base_url(cls, v: Optional[str]) -> Optional[str]:
        """Accept an absolute http(s) origin (optionally with a path); blank means unset."""
        if v is None or not v.strip():
            return None
        from urllib.parse import urlsplit
        value = v.strip().rstrip('/')
        parts = urlsplit(value)
        if parts.scheme not in ('http', 'https') or not parts.netloc or parts.query or parts.fragment:
            raise ValueError("MCP_PUBLIC_BASE_URL must be an http(s) URL such as https://argusai.example.com")
        return value

    @field_validator('JWT_SECRET_KEY', 'ENCRYPTION_KEY', mode='after')
    @classmethod
    def validate_required_secrets(cls, v: str, info) -> str:
        """Ensure critical security keys are provided and non-empty."""
        field_name = info.field_name
        if not v or not str(v).strip():
            raise ValueError(
                f"{field_name} is required and cannot be empty. "
                "Generate a secure value with: "
                "python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())' "
                "(for ENCRYPTION_KEY) or 'openssl rand -hex 32' (for JWT_SECRET_KEY)"
            )
        return v

    @field_validator('ENCRYPTION_KEY', mode='after')
    @classmethod
    def validate_encryption_key_format(cls, v: str) -> str:
        """Validate that ENCRYPTION_KEY is a valid Fernet key."""
        try:
            Fernet(v.encode() if isinstance(v, str) else v)
        except Exception as e:
            raise ValueError(
                f"ENCRYPTION_KEY is not a valid Fernet key: {e}. "
                "Generate a new one with: "
                "python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
            )
        return v

    @property
    def secrets_ready(self) -> bool:
        """Check if critical secrets (JWT + Encryption) are properly configured."""
        return bool(
            getattr(self, 'JWT_SECRET_KEY', None)
            and getattr(self, 'ENCRYPTION_KEY', None)
        )

    @property
    def ssl_ready(self) -> bool:
        """Check if SSL is properly configured and ready to use."""
        return (
            self.SSL_ENABLED
            and self.SSL_CERT_FILE is not None
            and self.SSL_KEY_FILE is not None
            and os.path.exists(self.SSL_CERT_FILE)
            and os.path.exists(self.SSL_KEY_FILE)
        )

    # APNS Configuration (Story P11-2.1)
    APNS_KEY_FILE: Optional[str] = None  # Path to .p8 auth key file
    APNS_KEY_ID: Optional[str] = None  # 10-character key identifier
    APNS_TEAM_ID: Optional[str] = None  # 10-character team identifier
    APNS_BUNDLE_ID: Optional[str] = None  # App bundle ID (e.g., com.argusai.app)
    APNS_USE_SANDBOX: bool = False  # Use sandbox for development

    @property
    def apns_ready(self) -> bool:
        """Check if APNS is properly configured and ready to use."""
        return (
            self.APNS_KEY_FILE is not None
            and self.APNS_KEY_ID is not None
            and self.APNS_TEAM_ID is not None
            and self.APNS_BUNDLE_ID is not None
            and os.path.exists(self.APNS_KEY_FILE)
        )

    # FCM Configuration (Story P11-2.2)
    FCM_PROJECT_ID: Optional[str] = None  # Firebase project ID
    FCM_CREDENTIALS_FILE: Optional[str] = None  # Path to service account JSON

    # Rate Limiting Configuration (Story P14-2.6)
    RATE_LIMIT_ENABLED: bool = True  # Enable/disable global rate limiting
    RATE_LIMIT_DEFAULT: str = "100/minute"  # Default rate limit for all endpoints
    RATE_LIMIT_READS: str = "100/minute"  # Rate limit for GET requests
    RATE_LIMIT_WRITES: str = "20/minute"  # Rate limit for POST/PUT/DELETE requests
    RATE_LIMIT_STORAGE_URI: Optional[str] = None  # Redis URI for distributed rate limiting (e.g., "redis://localhost:6379")

    # Refresh Token Endpoint Rate Limit (Phase A - Web Auth Refresh)
    REFRESH_RATE_LIMIT: str = "20/minute"  # Rate limit specifically for /auth/refresh (sensitive endpoint)

    # Read-only MCP connector (issue #648). The endpoint only accepts API keys
    # whose scopes include read:mcp and contain no write or admin scope.
    MCP_ENABLED: bool = True  # Kill switch for POST /api/v1/mcp
    MCP_RATE_LIMIT_PER_MINUTE: int = Field(default=60, ge=1, le=1000)  # Ceiling per key; a lower per-key limit wins
    MCP_THUMBNAIL_URL_TTL_SECONDS: int = Field(default=600, ge=30, le=3600)  # Signed thumbnail URL lifetime
    MCP_PUBLIC_BASE_URL: Optional[str] = None  # e.g. https://argusai.example.com; unset = relative thumbnail URLs

    # Local face / vehicle matching (#681). Declared so they can live in .env
    # (unknown .env keys are rejected at startup). Code reads them through
    # env_or_setting(), so a process environment variable still wins.
    ARGUS_FACE_MODEL_DIR: Optional[str] = None  # unset = backend/app/models/opencv_zoo
    ARGUS_VEHICLE_MODEL_DIR: Optional[str] = None  # unset = backend/app/models/mobilenet_ssd, then backend/models
    ARGUS_FACE_RECOGNIZER: Optional[str] = None  # unset = sface
    ARGUS_FACE_MATCH_THRESHOLD: Optional[float] = Field(default=None, ge=-1.0, le=1.0)  # unset = the face backend's own default
    ARGUS_FACE_MATCH_MARGIN: float = Field(default=0.05, ge=-1.0, le=1.0)
    ARGUS_VEHICLE_CROP_STRONG: float = Field(default=0.92, ge=-1.0, le=1.0)
    ARGUS_VEHICLE_CROP_SUPPORT: float = Field(default=0.80, ge=-1.0, le=1.0)
    ARGUS_VEHICLE_CROP_MARGIN: float = Field(default=0.03, ge=-1.0, le=1.0)
    ARGUS_OBJECT_ANALYSIS_TIMEOUT_S: float = Field(default=2.5, gt=0)  # per-object analysis cap before the vision call

    # Local vision model (Ollama, mlx-vlm, LM Studio: any OpenAI-compatible
    # /v1 server). Off by default. When enabled it only re-describes Protect
    # events whose cloud analysis failed ("AI analysis unavailable"), in the
    # background after the event is stored and notified, so a slow or stopped
    # local server never delays ingest, alerts, or notifications.
    LOCAL_VLM_ENABLED: bool = False
    LOCAL_VLM_BASE_URL: str = "http://127.0.0.1:11434/v1"
    LOCAL_VLM_MODEL: str = "qwen3-vl:4b-instruct"
    LOCAL_VLM_TIMEOUT_MS: int = Field(default=60_000, ge=5_000, le=300_000)  # One local call, not the live SLA
    LOCAL_VLM_MAX_IMAGE_SIDE: int = Field(default=1024, ge=256, le=2048)  # Downscale before sending (vision tokens)
    LOCAL_VLM_MAX_PENDING: int = Field(default=4, ge=1, le=32)  # Queue bound; extra failures are skipped
    LOCAL_VLM_ALLOW_REMOTE: bool = False  # Images stay on this host unless explicitly allowed

    # Local-first analysis (#691). "cloud" (default) keeps today's behaviour:
    # cloud providers first, the local model only as a background fallback.
    # "local" asks the local model first for every Protect event (needs
    # LOCAL_VLM_ENABLED) and uses the cloud chain only when the local answer
    # errors, is blank, scores below LOCAL_PRIMARY_MIN_CONFIDENCE, or cannot
    # start and finish within LOCAL_PRIMARY_MAX_WAIT_MS (queue wait + call).
    AI_PRIMARY: Literal["cloud", "local"] = "cloud"
    LOCAL_PRIMARY_MAX_WAIT_MS: int = Field(default=120_000, ge=5_000, le=600_000)
    LOCAL_PRIMARY_MIN_CONFIDENCE: int = Field(default=50, ge=0, le=100)
    # Cloud fallbacks allowed per local day while AI_PRIMARY=local. 0 = never
    # call cloud. Counted per event in memory (resets on restart, seeded from
    # today's cloud-described events at first use).
    CLOUD_FALLBACK_DAILY_CAP: int = Field(default=50, ge=0, le=10_000)
    # When the local answer is usable but describes a vehicle without naming
    # its make, ask the cloud chain once (within CLOUD_FALLBACK_DAILY_CAP and
    # AI_DISABLED_PROVIDERS) so make-based vehicle entity linking works (#755).
    LOCAL_PRIMARY_ESCALATE_VEHICLE_NO_MAKE: bool = True

    # Adjustable UniFi Protect stream (#691 Phase 3). Global defaults; each
    # camera can override any of them through its nullable ``stream_config``
    # JSON column (NULL = inherit). Admins can also override the stream/ring/VLM
    # window defaults at runtime through system settings (settings_protect_*,
    # settings_vlm_*). PROTECT_STREAM_ENABLED is the master switch for the
    # Protect stream manager (PR2): while it is false no stream is opened.
    # With it on and a camera's ring enabled, Protect events take their
    # detection-time key frame and VLM frames from the ring, falling back to
    # the snapshot/clip flow on any miss (PR3).
    PROTECT_STREAM_ENABLED: bool = False
    PROTECT_STREAM_CHANNEL: Literal["low", "medium", "high"] = "low"
    PROTECT_STREAM_SAMPLE_FPS: float = Field(default=1.0, ge=0.5, le=2.0)
    # continuous = run the Low motion/detector loop all the time; it never
    # turns into timer-driven VLM calls (VLM calls stay detection-triggered).
    PROTECT_STREAM_MODE: Literal["motion_gated", "continuous"] = "motion_gated"
    # High-channel compressed packet ring for detection-time key frames.
    PROTECT_RING_ENABLED: bool = False
    PROTECT_RING_SECONDS: int = Field(default=10, ge=2, le=30)
    # Hard per-camera memory cap (MB) for that ring. Oldest GOPs are dropped
    # first, so a high-bitrate stream keeps less than PROTECT_RING_SECONDS
    # rather than growing past the cap (10 Mbps x 30 s is ~38 MB).
    PROTECT_RING_MAX_MB: int = Field(default=48, ge=4, le=256)
    # Frames per VLM call taken from the ring around the detection time.
    VLM_WINDOW_SECONDS: float = Field(default=1.0, ge=0.5, le=10.0)
    VLM_FRAMES: int = Field(default=1, ge=1, le=8)
    # When Protect gives no detection peak, the VLM window is centred this many
    # seconds after the event start (or after "now" for state-change events),
    # so it lands once the subject is in view. 0 restores start-centred frames.
    VLM_ANCHOR_OFFSET_SECONDS: float = Field(default=1.5, ge=0.0, le=5.0)
    # Long side of the stored detection-time key frame (replaces 320x180 thumbs).
    VLM_FRAME_MAX_SIDE: int = Field(default=1280, ge=320, le=2048)
    # Structured-output mode for the OpenAI-compatible local server.
    # json_schema falls back to json_object if the server rejects it.
    LOCAL_VLM_RESPONSE_FORMAT: Literal["json_object", "json_schema"] = "json_object"
    # Which local server LOCAL_VLM_BASE_URL points at (#691 Phase 3 PR5).
    # "ollama" (default) keeps existing deployments unchanged. "mlx" is
    # mlx_vlm.server (e.g. http://127.0.0.1:8081/v1 with
    # mlx-community/Qwen3-VL-4B-Instruct-4bit). Both use the same
    # /v1/chat/completions request; only the readiness probe differs
    # (Ollama /api/tags, mlx-vlm /v1/models). Run only one local VLM server
    # at a time on a 16 GB machine.
    LOCAL_VLM_BACKEND: Literal["ollama", "mlx"] = "ollama"
    # Hard cap on images per local VLM request; an effective vlm_frames above
    # this is clamped down to it.
    LOCAL_VLM_MAX_FRAMES: int = Field(default=8, ge=1, le=8)

    # Night vehicle identification. Each part can be turned off on its own.
    # Low-light handling: detect dark / IR / grayscale frames, enhance them
    # before the local model sees them, tell the model not to guess colour,
    # and ignore colour when matching saved vehicles on those frames.
    NIGHT_VEHICLE_LOW_LIGHT_ENABLED: bool = True
    NIGHT_VEHICLE_ENHANCE_METHOD: Literal["clahe", "gamma", "none"] = "clahe"
    NIGHT_VEHICLE_DARK_LUMA: int = Field(default=70, ge=1, le=255)  # mean luma (0-255) below this = low light
    # Ask the cloud chain once (within CLOUD_FALLBACK_DAILY_CAP) when the local
    # model leaves a vehicle in a low-light frame unidentified.
    NIGHT_VEHICLE_ESCALATE_UNIDENTIFIED: bool = True
    # Headlight / lighting signature: the prompt asks for a structured
    # headlight_pattern, matched against a saved vehicle's
    # entity_metadata.distinguishing_traits.night_lighting_signature.
    NIGHT_VEHICLE_LIGHTING_MATCH_ENABLED: bool = True
    # Context guess: for an unidentified night vehicle arrival, store a
    # labelled "likely X (guess)" suggestion from recent departures and usual
    # arrival times. Never an entity link, alert, or sighting.
    NIGHT_VEHICLE_GUESS_ENABLED: bool = True
    NIGHT_VEHICLE_GUESS_LOOKBACK_HOURS: int = Field(default=18, ge=1, le=72)
    NIGHT_VEHICLE_GUESS_HISTORY_DAYS: int = Field(default=30, ge=1, le=180)
    NIGHT_VEHICLE_NIGHT_START_HOUR: int = Field(default=18, ge=0, le=23)  # box-local
    NIGHT_VEHICLE_NIGHT_END_HOUR: int = Field(default=7, ge=0, le=23)

    # Cloud provider controls. Comma-separated provider names to skip without
    # deleting their keys: openai, grok, claude (or anthropic), gemini (or google).
    AI_DISABLED_PROVIDERS: str = ""
    # Circuit breaker cooldowns. Quota / no-credit / HTTP 402 opens the
    # provider for AI_QUOTA_COOLDOWN_S, doubling on each repeat trip up to
    # AI_QUOTA_COOLDOWN_MAX_S (reset by a success). HTTP 429 without a quota
    # message opens it for AI_RATE_LIMIT_COOLDOWN_S.
    AI_QUOTA_COOLDOWN_S: float = Field(default=3600.0, ge=30.0, le=86_400.0)
    AI_QUOTA_COOLDOWN_MAX_S: float = Field(default=21_600.0, ge=30.0, le=604_800.0)
    AI_RATE_LIMIT_COOLDOWN_S: float = Field(default=300.0, ge=10.0, le=86_400.0)
    # Live single-image chain: overall budget and the first provider's cap.
    # The 3 s first-call cap cut off Grok often (Oct 12-19: ~115 timeouts).
    AI_SINGLE_IMAGE_SLA_MS: int = Field(default=5_000, ge=1_000, le=60_000)
    AI_SINGLE_FIRST_CALL_MS: int = Field(default=3_000, ge=1_000, le=60_000)

    # ArcFace (opt-in; select it with ARGUS_FACE_RECOGNIZER=arcface above).
    # ArcFace weights are user-supplied (non-commercial licence), never in the
    # repo and never downloaded automatically; see docs how-to-use/entities.
    # Declared here so these can live in .env (unknown .env keys are rejected).
    # A process environment variable of the same name wins.
    ARGUS_ARCFACE_MODEL_PATH: Optional[str] = None  # default backend/app/models/arcface/w600k_r50.onnx
    ARGUS_ARCFACE_SHA256: Optional[str] = None  # only for a different export than InsightFace buffalo_l

    # License-plate matching for KNOWN vehicles (off by default). Plates are
    # read on the vehicle crop, keyed with PLATE_HASH_SALT (HMAC-SHA256) and
    # compared with the keyed hashes saved on vehicle entities. Plain-text
    # plates are never stored or logged, and reads that match no saved
    # vehicle are dropped at once. Needs `pip install -r requirements-plates.txt`
    # and `python scripts/download_vehicle_model.py --only plate`.
    PLATE_RECOGNITION_ENABLED: bool = False
    PLATE_HASH_SALT: Optional[SecretStr] = None  # >= 16 random chars; keep out of git. Changing it orphans saved plates.
    PLATE_MODEL_DIR: Optional[str] = None  # default backend/app/models/plates
    PLATE_MIN_CONFIDENCE: float = Field(default=0.5, ge=0.0, le=1.0)  # weakest character a matching read may have
    PLATE_STRICT_CONFIDENCE: float = Field(default=0.85, ge=0.0, le=1.0)  # for a veto and for saving a plate read from an event
    PLATE_VETO_ENABLED: bool = True  # a confident read of another plate rules a saved vehicle out
    PLATE_TIME_BUDGET_MS: int = Field(default=800, ge=50, le=5000)  # per event, inside the object-analysis cap

    @property
    def fcm_ready(self) -> bool:
        """Check if FCM is properly configured and ready to use."""
        return (
            self.FCM_PROJECT_ID is not None
            and self.FCM_CREDENTIALS_FILE is not None
            and os.path.exists(self.FCM_CREDENTIALS_FILE)
        )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
    )


# Global settings instance
settings = Settings()


def env_or_setting(name: str):
    """Setting ``name``: a non-empty process environment variable wins (read at
    call time, as a raw string), otherwise the value on ``settings`` (.env or
    the declared default)."""
    raw = os.environ.get(name)
    if raw is not None and raw.strip():
        return raw
    return getattr(settings, name, None)
