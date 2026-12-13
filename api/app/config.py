from ipaddress import IPv4Network, IPv6Network, ip_network

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    DATABASE_URL: str = "postgresql+psycopg://arpw:changeme@127.0.0.1:5432/arpw"
    JWT_SECRET: str = "dev-only-change-me-32-bytes-min!!"
    JWT_TTL_SECONDS: int = 604800
    COOKIE_NAME: str = "arpw_session"
    COOKIE_SECURE: bool = False
    COOKIE_SAMESITE: str = "lax"
    COOKIE_PATH: str = "/"
    PUBLIC_ORIGINS: str = "http://localhost:8082,http://localhost:3001"
    CORS_ORIGINS: str = ""
    PUBLIC_APP_URL: str = "http://localhost:8082"
    EMBEDDING_PROVIDER: str = "local"
    EMBEDDING_MODEL: str = "sentence-transformers/all-MiniLM-L6-v2"
    EMBEDDING_DIM: int = 384
    OPENAI_CHAT_MODEL: str = "gpt-4o-mini"
    XAI_CHAT_MODEL: str = "grok-4.3"
    XAI_BASE_URL: str = "https://api.x.ai/v1"
    ANTHROPIC_CHAT_MODEL: str = "claude-sonnet-4-5"
    ANTHROPIC_API_URL: str = "https://api.anthropic.com/v1/messages"
    ANTHROPIC_VERSION: str = "2023-06-01"
    CHAT_TIMEOUT_SECONDS: int = 120
    CHAT_MAX_TOKENS: int = 4096
    CHAT_TEMPERATURE: float = 0.2
    MAX_FILE_SIZE: int = 10_485_760
    MAX_UPLOAD_BODY_BYTES: int = 12_582_912
    LITERATURE_FILE_CAP: int = 500
    PRIMARY_FILE_CAP: int = 100
    EXAMPLE_FILE_CAP: int = 10
    # Must match the user_papers_cap trigger (0008_user_paper_cap).
    PAPER_CAP: int = 100
    PAPER_LIST_LIMIT: int = 25
    # Stored rows, two per question (user + assistant).
    INTERROGATION_TURNS_PER_PAPER: int = 40
    INTERROGATION_TURNS_PER_USER: int = 64
    INTERROGATION_PAGE_SIZE: int = 20
    UPLOAD_BATCH_SIZE: int = 10
    SPA_UPLOAD_CONCURRENCY: int = 10
    CHUNK_SIZE: int = 1000
    CHUNK_OVERLAP: int = 200
    MIN_CHUNK_CHARS: int = 50
    MAX_CONTENT_CHARS: int = 2_000_000
    MAX_CHUNKS_PER_DOCUMENT: int = 2000
    MAX_PDF_PAGES: int = 2000
    MAX_DOCX_UNCOMPRESSED_BYTES: int = 104_857_600
    EXTRACT_MEMORY_LIMIT_BYTES: int = 1_073_741_824
    EXTRACT_TIMEOUT_SECONDS: int = 120
    EXTRACT_CONCURRENCY: int = 2
    # Per API process. Kept below the request thread pool (40) so slow uploads,
    # searches, and drafts cannot occupy every worker thread; extra ones get 429.
    SLOW_REQUEST_CONCURRENCY: int = 16
    STALE_PROCESSING_SECONDS: int = 600
    UPLOAD_ROOT: str = "/data/uploads"
    SMTP_HOST: str = "mail"
    SMTP_PORT: int = 1025
    SMTP_FROM: str = "noreply@localhost"
    EMAIL_TOKEN_TTL_SECONDS: int = 3600
    AUTH_EMAIL_RATE_PER_HOUR: int = 30
    AUTH_LOGIN_FAILURES_PER_HOUR: int = 5
    AUTH_LOGIN_ACCOUNT_FAILURES_PER_HOUR: int = 5
    # Peers allowed to name the client in X-Forwarded-For. Only the last hop is
    # used, so every peer listed here must append the address it accepted (nginx
    # $proxy_add_x_forwarded_for); everything before that hop is client-supplied.
    # Hosts are resolved by name, so the default "web" is the Compose nginx and
    # not the bridge gateway that published ports and other local clients arrive
    # from. Only list CIDRs whose every address is such a proxy.
    TRUSTED_PROXY_HOSTS: str = "web"
    TRUSTED_PROXY_CIDRS: str = ""
    BCRYPT_ROUNDS: int = 12
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 5

    @model_validator(mode="after")
    def reject_wildcard_origins(self) -> "Settings":
        public = [o.strip() for o in self.PUBLIC_ORIGINS.split(",") if o.strip()]
        if not public or "*" in public:
            raise ValueError("PUBLIC_ORIGINS must be a non-empty allowlist without *")
        cors = [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]
        if "*" in cors:
            raise ValueError("CORS_ORIGINS must not contain *")
        if len(self.JWT_SECRET) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters")
        try:
            self.trusted_proxy_networks
        except ValueError as exc:
            raise ValueError(f"TRUSTED_PROXY_CIDRS: {exc}") from None
        return self

    @property
    def trusted_proxy_networks(self) -> list[IPv4Network | IPv6Network]:
        return [
            ip_network(cidr.strip(), strict=False)
            for cidr in self.TRUSTED_PROXY_CIDRS.split(",")
            if cidr.strip()
        ]

    @property
    def trusted_proxy_hosts(self) -> list[str]:
        return [host.strip() for host in self.TRUSTED_PROXY_HOSTS.split(",") if host.strip()]

    @property
    def public_origin_list(self) -> list[str]:
        return [o.strip() for o in self.PUBLIC_ORIGINS.split(",") if o.strip()]

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]


settings = Settings()
