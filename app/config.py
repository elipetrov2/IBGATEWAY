"""Application configuration loaded from environment variables or an optional .env file."""

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

# --- Project Paths ---
# Resolves the repository root dynamically so relative paths (like data/market_data.db)
# work consistently regardless of which directory launches the process.
PROJECT_ROOT = Path(__file__).resolve().parent.parent


# --- Runtime Settings ---
class Settings(BaseSettings):
    """Central configuration for IB Gateway, SQLite storage, and FastAPI server."""

    # Load overrides from .env if present; ignore unrelated environment variables.
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # IB Gateway local socket settings (zero credentials stored or requested).
    ib_host: str = "127.0.0.1"
    ib_port: int = 4002
    ib_client_id: int = 1
    ib_paper_only: bool = True  # Safety guard: blocks orders unless account starts with "DU".
    ib_connect_timeout: float = 3.0

    # Market data storage, live quote polling cadence, and screener result cap.
    db_path: str = "data/market_data.db"
    live_poll_seconds: float = 3.0
    screener_limit: int = 30

    # Local web UI server binding.
    app_host: str = "127.0.0.1"
    app_port: int = 8000

    @property
    def resolved_db_path(self) -> Path:
        """Return an absolute filesystem path for the SQLite database file."""
        path = Path(self.db_path)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return path


# Singleton settings instance shared across backend modules.
settings = Settings()
