from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    app_name: str = "OrpheusAI Backend"

    # Prefer DATABASE_URL. Or set PGHOST/PGUSER/PGDATABASE(/PGPASSWORD) for Lakebase.
    database_url: str | None = None
    pg_host: str | None = Field(
        default=None, validation_alias=AliasChoices("PGHOST", "pg_host")
    )
    pg_port: int = Field(default=5432, validation_alias=AliasChoices("PGPORT", "pg_port"))
    pg_database: str = Field(
        default="databricks_postgres",
        validation_alias=AliasChoices("PGDATABASE", "pg_database"),
    )
    pg_user: str | None = Field(
        default=None, validation_alias=AliasChoices("PGUSER", "pg_user")
    )
    pg_password: str | None = Field(
        default=None, validation_alias=AliasChoices("PGPASSWORD", "pg_password")
    )

    # password = native Postgres role password (simplest for MVP)
    # oauth = Databricks service principal + rotating Lakebase tokens
    database_auth_mode: str = "password"
    # None = auto (SSL on for Lakebase hosts / oauth). Set true/false to override.
    database_ssl: bool | None = None

    databricks_host: str | None = None
    databricks_client_id: str | None = None
    databricks_client_secret: str | None = None
    lakebase_endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LAKEBASE_ENDPOINT", "ENDPOINT_NAME", "lakebase_endpoint"),
    )

    redis_url: str = "redis://localhost:6379/0"

    openai_api_key: str | None = None
    # Director / continuity / multimodal reasoning (stronger than screenplay drafting)
    openai_reasoning_model: str = "gpt-5.5"
    openai_screenplay_model: str = "gpt-4o"
    openai_transcription_model: str = "whisper-1"

    # Critic agent — persona critiques (OpenRouter VLM) + TRIBE engagement proxy
    openrouter_api_key: str | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    critic_vlm_model: str = "nvidia/nemotron-nano-12b-v2-vl:free"
    critic_vlm_max_attempts: int = 3
    tribe_base_url: str = "https://188pp6dxt4j5iu-8000.proxy.runpod.net"
    tribe_poll_interval_seconds: float = 5.0
    tribe_timeout_seconds: int = 600
    critic_frame_interval_seconds: float = 3.0
    critic_max_frames: int = 10
    critic_scratch_path: str = "./storage/critic"
    critic_scratch_ttl_seconds: int = 21600  # ~6h, matches TRIBE's own cleanup window
    critic_jobs_per_minute: int = 5
    # Empty = use the binary bundled by imageio-ffmpeg. Set only to override with
    # a system ffmpeg (e.g. one built with codecs the bundled build lacks).
    ffmpeg_path: str | None = None

    object_storage_endpoint: str | None = None
    object_storage_bucket: str = "orpheus-assets"
    object_storage_access_key: str | None = None
    object_storage_secret_key: str | None = None
    object_storage_local_path: str = "./storage"

    media_service_base_url: str = "http://localhost:8001"
    media_service_token: str | None = None
    media_webhook_secret: str = "dev-webhook-secret"

    director_min_score: float = 7.5
    max_scene_revisions: int = 2
    agent_timeout_seconds: int = 120
    media_job_timeout_seconds: int = 900

    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    sql_echo: bool = False

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def use_local_storage(self) -> bool:
        return not self.object_storage_endpoint

    @property
    def use_lakebase_oauth(self) -> bool:
        return self.database_auth_mode.lower() == "oauth"


settings = Settings()
