import os
from pathlib import Path

from dotenv import dotenv_values
from pydantic import BaseModel, Field, SecretStr

ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseModel):
    db_path: Path = ROOT / "data/scanner.sqlite3"
    rules_path: Path = ROOT / "config/settlement.json"
    collect: bool = True
    playwright_headless: bool = False
    discovery_s: int = Field(120, ge=30)
    snapshot_s: int = Field(25, ge=5)
    history_s: int = Field(3600, ge=300)
    depth_levels: int = Field(12, ge=1, le=100)
    stale_s: int = Field(90, ge=5)
    prematch_stale_s: int = Field(7200, ge=90)
    min_ask_size: float = Field(1, ge=0)
    threshold_pp: float = Field(3.0, gt=0, le=100)
    move_pct: float = Field(5.0, gt=0)
    reaction_s: int = Field(60, ge=1)
    api_sport_key: SecretStr = SecretStr("")
    api_sport_auto_poll: bool = False
    api_sport_poll_s: int = Field(3600, ge=60)
    api_sport_daily_limit: int = Field(100, ge=0, le=100)
    telegram_token: SecretStr = SecretStr("")
    telegram_chat: str = ""
    alert_types: str = "gap,move,lag,start,disconnect,recovery"
    alert_cooldown_s: int = Field(600, ge=1)

    @classmethod
    def load(cls) -> "Settings":
        env = {**dotenv_values(ROOT / ".env"), **os.environ}
        return cls.model_validate({key: env[key.upper()] for key in cls.model_fields if key.upper() in env})
