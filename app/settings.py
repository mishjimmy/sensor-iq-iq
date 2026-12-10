"""Runtime configuration, read from environment variables (or a .env file)."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Grist
    grist_api_key: str = ""
    grist_server: str = ""  # e.g. https://eisv2.getgrist.com
    grist_doc_id: str = "hvoLt8XVgH1nGhrV7KAH6B"
    grist_sync_interval_s: float = 30
    grist_map_refresh_s: float = 600

    # NocoDB readback (e.g. MW EIS Service Tasks -> Tasks): blank token or table = off
    nocodb_url: str = "https://app.nocodb.com"
    nocodb_api_token: str = ""
    nocodb_table_id: str = ""
    nocodb_base_id: str = ""  # lets the service add chip options via the v3 field API
    nocodb_sync_interval_s: float = 5    # after a status change, wait this long so a burst goes in one write
    nocodb_refresh_s: float = 3600       # safety re-read of the task rows (edits arrive via the hook)
    nocodb_hook_token: str = ""          # shared secret for POST /api/nocodb/hook (blank = hook off)
    nocodb_circuits_field: str = "Circuits"
    nocodb_status_field: str = ""  # optional one-word summary column (e.g. "Circuit Status"); blank = not used
    nocodb_detail_field: str = "Circuit Detail"
    nocodb_changed_field: str = "Circuit Last Change"

    # Panels
    panels_file: str = "panels.yaml"
    poll_interval_s: float = 5
    poll_timeout_s: float = 3
    offline_after_failures: int = 3

    # History (charts on /stats)
    history_db: str = "history.db"
    history_days: int = 90

    # Web
    admin_token: str = ""
    host: str = "0.0.0.0"
    port: int = 8080

    @property
    def nocodb_enabled(self) -> bool:
        return bool(self.nocodb_url and self.nocodb_api_token and self.nocodb_table_id)

    @property
    def grist_enabled(self) -> bool:
        return bool(self.grist_api_key and self.grist_server and self.grist_doc_id)


@lru_cache
def get_settings() -> Settings:
    return Settings()
