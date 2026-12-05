"""Минимальный клиент Telegram Bot API на стандартной библиотеке (urllib)."""
import json
import logging
import time
import urllib.error
import urllib.request

log = logging.getLogger("telegram_api")


class TelegramError(Exception):
    def __init__(self, method: str, code: int, description: str, retry_after: int = 0):
        super().__init__(f"{method}: [{code}] {description}")
        self.method = method
        self.code = code
        self.description = description
        self.retry_after = retry_after


class TelegramNetworkError(Exception):
    """Сеть недоступна / таймаут (токен в текст ошибки не попадает)."""


class TelegramAPI:
    def __init__(self, token: str, base: str = "https://api.telegram.org", timeout: int = 40):
        self._url = f"{base.rstrip('/')}/bot{token}/"
        self.timeout = timeout

    def call(self, method: str, params: dict | None = None, timeout: int | None = None, retries: int = 2):
        data = json.dumps(params or {}).encode("utf-8")
        for attempt in range(retries + 1):
            req = urllib.request.Request(
                self._url + method, data=data, headers={"Content-Type": "application/json"}
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                try:
                    payload = json.loads(e.read().decode("utf-8"))
                except Exception:
                    raise TelegramError(method, e.code, "HTTP error") from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                raise TelegramNetworkError(f"{method}: {type(e).__name__}") from None
            if payload.get("ok"):
                return payload.get("result")
            code = payload.get("error_code", 0)
            retry_after = (payload.get("parameters") or {}).get("retry_after", 0)
            if code == 429 and attempt < retries:
                log.warning("429 на %s, жду %s с", method, retry_after)
                time.sleep(min(retry_after or 1, 30))
                continue
            raise TelegramError(method, code, payload.get("description", ""), retry_after)
