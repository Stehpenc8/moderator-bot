"""Настройки бота: переменные окружения и необязательный файл .env."""
import os
from dataclasses import dataclass
from pathlib import Path


def load_env_file(path: str = ".env") -> None:
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass
class Config:
    token: str
    db_path: str = "moderator.db"
    api_base: str = "https://api.telegram.org"
    default_interval: int = 100   # через сколько сообщений напоминать правила
    warn_ttl: int = 15            # через сколько секунд удалять предупреждение бота (0 — не удалять)
    flood_max: int = 5            # больше стольких сообщений ...
    flood_window: int = 10        # ... за столько секунд считается флудом
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Config":
        load_env_file()
        token = os.environ.get("BOT_TOKEN", "").strip()
        if not token or "вставьте" in token:
            raise SystemExit("Не задан BOT_TOKEN. Создайте файл .env (см. .env.example) и впишите токен от @BotFather.")
        return cls(
            token=token,
            db_path=os.environ.get("DB_PATH", "moderator.db"),
            api_base=os.environ.get("API_BASE", "https://api.telegram.org").rstrip("/"),
            default_interval=int(os.environ.get("DEFAULT_INTERVAL", "100")),
            warn_ttl=int(os.environ.get("WARN_TTL", "15")),
            flood_max=int(os.environ.get("FLOOD_MAX", "5")),
            flood_window=int(os.environ.get("FLOOD_WINDOW", "10")),
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )
