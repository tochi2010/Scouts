from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]

class Settings(BaseSettings):
    app_env: str = "local"
    database_url: str = "sqlite:///./data/scout.db"
    host: str = "127.0.0.1"
    port: int = 8000
    analysis_mode: str = "LOCAL_ONLY"
    gemini_api_key: str | None = None
    nvidia_api_key: str | None = None
    roboflow_api_key: str | None = None
    twitch_client_id: str | None = None
    twitch_client_secret: str | None = None
    github_token: str | None = None
    ftcscout_event_code: str | None = None
    recordings_dir: str = "recordings"
    exports_dir: str = "exports"
    # Matches are independent jobs. Keep this bounded to avoid saturating the
    # local machine or NVIDIA rate limits; override with MAX_WORKERS when needed.
    max_workers: int = 3
    paid_budget_usd: float = 0
    model_config = SettingsConfigDict(env_file=(ROOT / "API_KEYS.txt", ROOT / ".env"),
                                      env_ignore_empty=True, extra="ignore")

settings = Settings()
for relative in (settings.recordings_dir, settings.exports_dir, "data", "models"):
    (ROOT / relative).mkdir(parents=True, exist_ok=True)
