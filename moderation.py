"""Ядро модерации: чистые функции без обращения к Telegram и БД (поэтому легко тестируются)."""
import re
import time
import unicodedata
from collections import defaultdict, deque
from dataclasses import dataclass, field

from defaults import (
    DEFAULT_BANNED_WORDS, DEFAULT_SPAM_PHRASES, FORBIDDEN_SCRIPT_PREFIXES,
    INVISIBLE_CHARS, LINK_TLDS, SUBSTRING_BANNED,
)

CYR = re.compile(r"[а-я]")
LOOKALIKE = str.maketrans({
    "a": "а", "e": "е", "o": "о", "p": "р", "c": "с", "x": "х", "y": "у",
    "k": "к", "m": "м", "t": "т", "h": "н", "b": "в", "0": "о", "3": "з",
})
_SPACED = re.compile(r"(?<!\w)(?:\w[ .\-_*,]+){2,}\w(?!\w)")
_SEP = re.compile(r"[ .\-_*,]")
_REPEATS = re.compile(r"(\w)\1+")

_TLD_RE = "|".join(sorted(map(re.escape, LINK_TLDS), key=len, reverse=True))
URL_RE = re.compile(r"(?i)\b(?:https?://|www\.|tg://)[^\s]+")
BARE_RE = re.compile(
    r"(?i)(?<![\w@.\-])((?:[a-z0-9а-яё](?:[a-z0-9а-яё\-]{0,61}[a-z0-9а-яё])?\.)+(?:" + _TLD_RE + r"))(?![\w\-])"
)


@dataclass
class Violation:
    kind: str    # banned_word | link | banned_char | spam | flood
    detail: str  # что именно сработало (слово, домен, символ ...)
    also_delete: list = field(default_factory=list)  # id прежних сообщений, которые тоже нужно удалить (повторы)


# Семейство «еб…» ищется только в начале слова или после приставки: так «заебись» ловится, а «небанальный», «хлебал» — нет.
_PREFIXES = "за|на|по|у|вы|съ?|объ?|от|до|про|раз|рас|при|пере|об|под|вз|вс|ис|из|недо|не"
EB_RE = re.compile(r"(?<![а-яa-z0-9])(?:" + _PREFIXES + r")?еб(?:ан|ат|ал|ну|ун|ыр|ет|ут|ук|ло|еш|ись)")


# ---------- нормализация текста ----------
def strip_invisible(s: str) -> str:
    return "".join(
        c for c in s
        if ord(c) not in INVISIBLE_CHARS and c not in ("‌", "‍") and unicodedata.category(c) != "Mn"
    )


def normalize_word(w: str) -> str:
    return strip_invisible(unicodedata.normalize("NFKC", w)).lower().replace("ё", "е").strip()


def variants(text: str) -> list[str]:
    """Несколько «очищенных» вариантов текста: против подмены букв, разделителей и растяжек."""
    s = strip_invisible(unicodedata.normalize("NFKC", text)).lower().replace("ё", "е")
    s2 = re.sub(r"\w+", lambda m: m.group(0).translate(LOOKALIKE) if CYR.search(m.group(0)) else m.group(0), s)
    out = [s]
    for v in (s2, _SPACED.sub(lambda m: _SEP.sub("", m.group(0)), s2)):
        if v not in out:
            out.append(v)
    for v in list(out):
        r = _REPEATS.sub(r"\1", v)
        if r not in out:
            out.append(r)
    return out


def find_word(text: str, entries) -> str | None:
    """Ищет запрещённое слово/фразу. Слово совпадает с НАЧАЛОМ слова в тексте, фраза — с начала слова."""
    for v in variants(text):
        toks = re.findall(r"\w+", v)
        joined = " " + " ".join(toks)
        for e in entries:
            if " " in e:
                if " " + e in joined:
                    return e
            elif any(t.startswith(e) for t in toks):
                return e
    return None


def find_bad_word_inside(text: str) -> str | None:
    """Сильные основы ищутся внутри слова (ловит «склеенные» слова), семейство «еб…» — по границе слова."""
    for v in variants(text):
        for tok in re.findall(r"\w+", v):
            for stem in SUBSTRING_BANNED:
                if stem in tok:
                    return stem
        m = EB_RE.search(v)
        if m:
            return m.group(0).strip()
    return None


# ---------- ссылки ----------
def _utf16_slice(text: str, offset: int, length: int) -> str:
    raw = text.encode("utf-16-le")
    return raw[offset * 2:(offset + length) * 2].decode("utf-16-le", errors="ignore")


def host_of(url: str) -> str:
    u = re.sub(r"(?i)^(?:https?://|tg://)", "", url.strip())
    u = re.split(r"[/?#:]", u, maxsplit=1)[0]
    u = u.lower()
    return u[4:] if u.startswith("www.") else u


def find_links(text: str, entities: list[dict]) -> list[str]:
    """Возвращает список хостов всех ссылок в сообщении."""
    hosts = []
    for e in entities or []:
        if e.get("type") == "url":
            hosts.append(host_of(_utf16_slice(text, e["offset"], e["length"])))
        elif e.get("type") == "text_link" and e.get("url"):
            hosts.append(host_of(e["url"]))
    for m in URL_RE.finditer(text):
        hosts.append(host_of(m.group(0)))
    for m in BARE_RE.finditer(text):
        hosts.append(host_of(m.group(1)))
    return [h for h in dict.fromkeys(hosts) if h]


def domain_allowed(host: str, allowed) -> bool:
    return any(host == d or host.endswith("." + d) for d in allowed)


# ---------- запрещённые символы ----------
def find_bad_char(text: str) -> str | None:
    for c in text:
        if ord(c) in INVISIBLE_CHARS:
            return f"U+{ord(c):04X}"
        if unicodedata.name(c, "").startswith(FORBIDDEN_SCRIPT_PREFIXES):
            return c
    return None


class Moderator:
    def __init__(self, flood_max: int = 5, flood_window: int = 10, dup_max: int = 3, dup_window: int = 60):
        self.flood_max, self.flood_window = flood_max, flood_window
        self.dup_max, self.dup_window = dup_max, dup_window
        self._times: dict[tuple, deque] = defaultdict(deque)
        self._dups: dict[tuple, deque] = defaultdict(deque)

    def check(self, chat_id: int, user_id: int, text: str, entities: list[dict] | None = None,
              custom_words=(), allowed_domains=(), now: float | None = None, record: bool = True,
              msg_id: int | None = None) -> Violation | None:
        """Проверяет одно сообщение. record=False — «сухая» проверка (без учёта флуда), для /check."""
        now = time.time() if now is None else now
        entities = entities or []
        key = (chat_id, user_id)

        if text:
            ch = find_bad_char(text)
            if ch:
                return Violation("banned_char", ch)
            for host in find_links(text, entities):
                if not domain_allowed(host, allowed_domains):
                    return Violation("link", host)
            w = find_word(text, [*DEFAULT_BANNED_WORDS, *custom_words]) or find_bad_word_inside(text)
            if w:
                return Violation("banned_word", w)
            sp = find_word(text, DEFAULT_SPAM_PHRASES)
            if sp:
                return Violation("spam", sp)
            letters = [c for c in text if c.isalpha()]
            if len(letters) >= 20 and sum(c.isupper() for c in letters) / len(letters) >= 0.8:
                return Violation("spam", "КАПС")
            if sum(1 for e in entities if e.get("type") in ("mention", "text_mention")) >= 5:
                return Violation("spam", "массовые упоминания")

        if not record:
            return None

        # дубликаты (один и тот же длинный текст несколько раз подряд)
        if text and len(text) >= 10:
            norm = variants(text)[0]
            dq = self._dups[key]
            while dq and now - dq[0][0] > self.dup_window:
                dq.popleft()
            entry = [now, norm, msg_id, False]          # [время, текст, id сообщения, уже удалено]
            dq.append(entry)
            same = [e for e in dq if e[1] == norm]
            if len(same) >= self.dup_max:
                earlier = [e[2] for e in same[:-1] if e[2] is not None and not e[3]]
                for e in same:
                    e[3] = True
                return Violation("spam", "повтор одного сообщения", also_delete=earlier)

        # флуд (много сообщений за короткое время)
        dq = self._times[key]
        while dq and now - dq[0] > self.flood_window:
            dq.popleft()
        dq.append(now)
        if len(dq) > self.flood_max:
            return Violation("flood", f"{len(dq)} сообщ. за {self.flood_window} с")
        return None
