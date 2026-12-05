"""Telegram-бот для модерации чата. Запуск: python bot.py"""
import logging
import re
import threading
import time

from config import Config
from db import Database
from defaults import DEFAULT_RULES, KIND_TITLES
from moderation import Moderator, normalize_word
from telegram_api import TelegramAPI, TelegramError, TelegramNetworkError

log = logging.getLogger("bot")

# Команды, которые видят и могут выполнять только администраторы (меню команд в Telegram тоже только у них).
ADMIN_MENU = [
    ("panel", "Панель управления с кнопками (откроется в личке)"),
    ("status", "Состояние бота и его права в чате"),
    ("stats", "Статистика нарушений за N дней"),
    ("check", "Проверить текст, ничего не удаляя"),
    ("addrule", "Добавить правило следующим пунктом"),
    ("delrule", "Удалить правило по номеру"),
    ("setrules", "Заменить все правила новым текстом"),
    ("interval", "Как часто напоминать правила (в сообщениях)"),
    ("mode", "Режим: delete (удалять) или log (только запись)"),
    ("notify", "Предупреждения в чате: on или off"),
    ("testmode", "Проверять и сообщения админов: on или off"),
    ("addword", "Добавить запрещённые слова через запятую"),
    ("delword", "Убрать запрещённое слово"),
    ("words", "Список своих запрещённых слов"),
    ("allowdomain", "Разрешить сайт (домен)"),
    ("disallowdomain", "Убрать сайт из разрешённых"),
    ("domains", "Список разрешённых сайтов"),
    ("rules", "Показать правила чата"),
    ("help", "Справка"),
]
ADMIN_COMMANDS = {c for c, _ in ADMIN_MENU} - {"rules", "help"}

# Команды, которым нужен текст. Если админ нажал подсказку в меню и команда отправилась без текста,
# бот просит прислать его следующим сообщением (в личке), а не отвечает ошибкой.
PROMPTS = {
    "check": "Пришлите текст или ссылку, которые нужно проверить. Ничего не удалю, только скажу вердикт.",
    "addrule": "Пришлите текст нового правила — добавлю его следующим пунктом.",
    "delrule": "Пришлите номер правила, которое нужно удалить.",
    "setrules": "Пришлите новый текст правил: каждая строка станет отдельным пунктом. Старые правила будут заменены.",
    "interval": "Пришлите число — как часто (в сообщениях) напоминать правила, от 2 до 10000.",
    "addword": "Пришлите запрещённые слова через запятую.",
    "delword": "Пришлите слово, которое нужно убрать из запрещённых.",
    "allowdomain": "Пришлите домен сайта, который нужно разрешить, например github.com.",
    "disallowdomain": "Пришлите домен, который нужно убрать из разрешённых.",
}
CHOICES = {"mode": ("delete", "log"), "notify": ("on", "off"), "testmode": ("on", "off")}


def rules_lines(text: str | None) -> list[str]:
    """Правила хранятся строками без номеров; номера ставятся при показе."""
    return [re.sub(r"^\s*\d+[.)]\s*", "", ln).strip() for ln in (text or DEFAULT_RULES).split("\n") if ln.strip()]


def format_rules(text: str | None) -> str:
    return "\n".join(f"{i}. {ln}" for i, ln in enumerate(rules_lines(text), 1))

PUBLIC_HELP = ("Я бот-модератор этого чата: убираю спам, ссылки, запрещённые слова и флуд, "
               "а раз в несколько десятков сообщений напоминаю правила.\n\n/rules — показать правила")

ADMIN_HELP = "Команды администратора (видны только вам):\n\n" + "\n".join(
    f"/{c} — {d}" for c, d in ADMIN_MENU) + (
    "\n\nУдобнее всего: /panel — кнопки для основных настроек. Команды можно писать и в чате, и мне в личку "
    "(в личке они относятся к выбранному в /panel чату). Ответы на команды из чата приходят вам в личку, "
    "сама команда из чата удаляется — обычные участники её не видят.")

PRIVATE_NO_CHATS = (
    "Привет! Я бот-модератор для групповых чатов.\n\n"
    "1. Добавьте меня в группу.\n"
    "2. Сделайте меня администратором с правом «Удаление сообщений».\n"
    "3. Напишите в группе любое сообщение, затем вернитесь сюда и отправьте /panel.\n\n"
    "Если вы уже сделали это, а чат не появился — проверьте, что вы администратор этого чата.")


def parse_command(text: str, entities: list[dict], bot_username: str):
    """Возвращает (команда, аргументы), None если это не команда, или ('', '') если команда для другого бота."""
    if not text.startswith("/"):
        return None
    if not any(e.get("type") == "bot_command" and e.get("offset") == 0 for e in entities or []):
        return None
    head, _, rest = text.partition(" ")
    head2, _, rest2 = text.partition("\n")
    if len(head2) < len(head):
        head, rest = head2, rest2
    cmd = head[1:]
    target = ""
    if "@" in cmd:
        cmd, target = cmd.split("@", 1)
    if target and target.lower() != bot_username.lower():
        return ("", "")
    return cmd.lower(), rest.strip()


class ModeratorBot:
    def __init__(self, api: TelegramAPI, db: Database, cfg: Config):
        self.api, self.db, self.cfg = api, db, cfg
        self.mod = Moderator(cfg.flood_max, cfg.flood_window)
        self.me_id = 0
        self.username = ""
        self._admins: dict[int, tuple[float, set[int]]] = {}
        self._last_warn: dict[tuple[int, int], float] = {}
        self._last_rights_notice: dict[int, float] = {}
        self._pending: dict[int, tuple[str, int, float]] = {}   # админ -> (команда, чат, когда ждём текст)

    # ---------- запуск ----------
    def run(self) -> None:
        me = self.api.call("getMe")
        self.me_id, self.username = me["id"], me.get("username", "")
        log.info("Бот @%s запущен", self.username)
        self.setup_commands()
        offset = None
        backoff = 1
        while True:
            try:
                params = {"timeout": 30,
                          "allowed_updates": ["message", "edited_message", "my_chat_member", "callback_query"]}
                if offset is not None:
                    params["offset"] = offset
                updates = self.api.call("getUpdates", params, timeout=45)
                backoff = 1
                for u in updates:
                    offset = u["update_id"] + 1
                    self.handle_update(u)
            except TelegramNetworkError as e:
                log.warning("Нет связи с Telegram (%s), повтор через %s с", e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
            except TelegramError as e:
                log.error("Ошибка API: %s", e)
                time.sleep(3)
            except KeyboardInterrupt:
                log.info("Остановлено")
                return

    def setup_commands(self) -> None:
        """Меню команд: обычным участникам — только /rules и /help, администраторам и в личке — полный список."""
        public = [("rules", "Показать правила чата"), ("help", "Справка")]
        for scope, cmds in (({"type": "default"}, public),
                            ({"type": "all_chat_administrators"}, ADMIN_MENU),
                            ({"type": "all_private_chats"}, ADMIN_MENU)):
            try:
                self.api.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in cmds],
                                                "scope": scope})
            except (TelegramError, TelegramNetworkError) as e:
                log.warning("Не удалось настроить меню команд: %s", e)

    def handle_update(self, u: dict) -> None:
        try:
            if "message" in u:
                self.on_message(u["message"], edited=False)
            elif "edited_message" in u:
                self.on_message(u["edited_message"], edited=True)
            elif "my_chat_member" in u:
                self.on_my_chat_member(u["my_chat_member"])
            elif "callback_query" in u:
                self.on_callback(u["callback_query"])
        except TelegramNetworkError:
            raise
        except Exception:
            log.exception("Ошибка при обработке обновления %s", u.get("update_id"))

    # ---------- вспомогательное ----------
    def send(self, chat_id: int, text: str, ttl: int = 0, markup: dict | None = None, quiet: bool = False) -> int | None:
        params = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
        if markup:
            params["reply_markup"] = markup
        try:
            m = self.api.call("sendMessage", params)
        except TelegramError as e:
            (log.debug if quiet else log.warning)("Не удалось отправить сообщение: %s", e)
            return None
        if ttl > 0:
            t = threading.Timer(ttl, self.delete, args=(chat_id, m["message_id"]))
            t.daemon = True
            t.start()
        return m["message_id"]

    def delete(self, chat_id: int, message_id: int) -> tuple[bool, str]:
        try:
            self.api.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
            return True, ""
        except TelegramError as e:
            return False, e.description
        except TelegramNetworkError as e:
            return False, str(e)

    def admin_ids(self, chat_id: int, force: bool = False) -> set[int]:
        cached = self._admins.get(chat_id)
        if cached and not force and time.time() - cached[0] < 300:
            return cached[1]
        try:
            res = self.api.call("getChatAdministrators", {"chat_id": chat_id})
            ids = {m["user"]["id"] for m in res}
        except TelegramError as e:
            log.warning("getChatAdministrators: %s", e)
            ids = cached[1] if cached else set()
        self._admins[chat_id] = (time.time(), ids)
        return ids

    def is_admin(self, chat_id: int, user_id: int, force: bool = True) -> bool:
        if user_id in self.admin_ids(chat_id):
            return True
        return force and user_id in self.admin_ids(chat_id, force=True)

    def admin_chats(self, user_id: int) -> list:
        return [r for r in self.db.all_chats()[:40] if self.is_admin(r["chat_id"], user_id, force=False)]

    @staticmethod
    def who(user: dict) -> str:
        return ("@" + user["username"]) if user.get("username") else (user.get("first_name") or str(user.get("id")))

    # ---------- события ----------
    def on_my_chat_member(self, ev: dict) -> None:
        chat = ev["chat"]
        if chat["type"] not in ("group", "supergroup"):
            return
        old = (ev.get("old_chat_member") or {}).get("status", "left")
        new = ev["new_chat_member"]["status"]
        if new in ("left", "kicked"):
            if self.db.get_chat(chat["id"]):
                self.db.set_chat(chat["id"], greeted=0)
            return
        row = self.db.ensure_chat(chat["id"], chat.get("title", ""))
        # Приветствие — один раз и только когда бота именно добавили участником.
        # Назначение админом, смена прав и переход группы в супергруппу приветствие не повторяют.
        if old in ("left", "kicked") and not row["greeted"]:
            self.db.set_chat(chat["id"], greeted=1)
            if new == "member":
                self.send(chat["id"], "Привет! Я бот-модератор. Чтобы я мог удалять сообщения, сделайте меня "
                                      "администратором с правом «Удаление сообщений». Правила чата: /rules. "
                                      "Администраторам: откройте личный чат со мной, нажмите Start и отправьте /panel.")

    def on_message(self, msg: dict, edited: bool) -> None:
        chat = msg["chat"]
        if chat["type"] == "private":
            if not edited:
                self.on_private(msg)
            return
        if chat["type"] not in ("group", "supergroup"):
            return
        if msg.get("migrate_to_chat_id"):                     # группа стала супергруппой — у неё новый id
            self.db.migrate_chat(chat["id"], msg["migrate_to_chat_id"])
            return
        if msg.get("migrate_from_chat_id"):
            self.db.ensure_chat(chat["id"], chat.get("title", ""))
            self.db.migrate_chat(msg["migrate_from_chat_id"], chat["id"])
            return
        user = msg.get("from") or {}
        text = msg.get("text") or msg.get("caption") or ""
        entities = msg.get("entities") or msg.get("caption_entities") or []
        row = self.db.ensure_chat(chat["id"], chat.get("title", ""))

        cmd = parse_command(text, entities, self.username) if msg.get("text") else None
        if cmd is not None:
            if cmd[0] and not edited:
                self.on_group_command(msg, row, cmd[0], cmd[1])
            return

        if not edited:
            self.db.inc_daily(chat["id"], messages=1)
            counter = self.db.bump_counter(chat["id"])

        if not self.is_exempt(msg, row):
            v = self.mod.check(chat["id"], user.get("id", 0), text, entities,
                               self.db.words(chat["id"]), self.db.domains(chat["id"]),
                               record=not edited, msg_id=msg["message_id"])
            if v:
                self.apply_violation(msg, row, v)

        if not edited and counter >= row["interval_msgs"]:
            self.send_rules(chat["id"], row, reminder=True)

    def is_exempt(self, msg: dict, row) -> bool:
        user = msg.get("from") or {}
        if msg.get("is_automatic_forward") or user.get("id") == 777000:
            return True
        if row["test_mode"]:          # включена проверка админов (по умолчанию)
            return False
        sender_chat = msg.get("sender_chat")
        if sender_chat and sender_chat.get("id") == msg["chat"]["id"]:  # админ, пишущий анонимно
            return True
        return bool(user.get("id")) and self.is_admin(msg["chat"]["id"], user["id"])

    def apply_violation(self, msg: dict, row, v) -> None:
        chat_id, user = msg["chat"]["id"], msg.get("from") or {}
        reason = KIND_TITLES[v.kind]
        if row["mode"] == "log":
            action = "logged"
        else:
            ok, err = self.delete(chat_id, msg["message_id"])
            for old_id in v.also_delete:            # повторы удаляем вместе с прежними копиями
                self.delete(chat_id, old_id)
            action = "deleted" if ok else "delete_failed"
            if not ok:
                log.warning("Не удалось удалить сообщение: %s", err)
                if time.time() - self._last_rights_notice.get(chat_id, 0) > 600:
                    self._last_rights_notice[chat_id] = time.time()
                    self.send(chat_id, f"Не могу удалить сообщение ({err}). Сделайте меня администратором "
                                       f"с правом «Удаление сообщений» (проверка: /status).", ttl=self.cfg.warn_ttl * 4)
        self.db.add_violation(chat_id, user.get("id"), user.get("username") or user.get("first_name") or "",
                              v.kind, v.detail, action)
        log.info("chat=%s user=%s %s (%s) -> %s", chat_id, user.get("id"), v.kind, v.detail, action)
        if action == "deleted" and row["notify"]:
            key = (chat_id, user.get("id", 0))
            if time.time() - self._last_warn.get(key, 0) >= 30:   # не засоряем чат предупреждениями
                self._last_warn[key] = time.time()
                self.send(chat_id, f"⚠️ {self.who(user)}, сообщение удалено: {reason}.", ttl=self.cfg.warn_ttl)

    def send_rules(self, chat_id: int, row, reminder: bool) -> None:
        text = "📌 Правила чата\n\n" + format_rules(row["rules_text"])
        if reminder:
            if row["last_rules_msg"]:          # убираем прошлое напоминание, чтобы не копились
                self.delete(chat_id, row["last_rules_msg"])
            text += f"\n\n(Напоминание каждые {row['interval_msgs']} сообщений. Все правила: /rules)"
        mid = self.send(chat_id, text)
        if reminder:
            self.db.set_chat(chat_id, msg_counter=0, last_rules_msg=mid)
            self.db.inc_daily(chat_id, reminders=1)

    # ---------- команды в группе ----------
    def on_group_command(self, msg: dict, row, cmd: str, args: str) -> None:
        chat_id, user = msg["chat"]["id"], msg.get("from") or {}
        if cmd in ("start", "help"):
            self.send(chat_id, PUBLIC_HELP)
            return
        if cmd == "rules":
            self.send_rules(chat_id, row, reminder=False)
            return
        if cmd != "panel" and cmd not in ADMIN_COMMANDS:
            return
        anonymous = (msg.get("sender_chat") or {}).get("id") == chat_id
        if not (anonymous or self.is_admin(chat_id, user.get("id", 0))):
            return                                  # обычным участникам админские команды не раскрываем
        self.delete(chat_id, msg["message_id"])     # саму команду из чата убираем
        uid = user.get("id")

        def reply(text, markup=None):
            if uid and not anonymous and self.send(uid, text, markup=markup, quiet=True):
                return
            self.send(chat_id, text + "\n\n(Чтобы ответы приходили в личку, откройте чат со мной и нажмите Start.)",
                      ttl=20)

        if cmd == "panel":
            if uid:
                self.db.set_session(uid, chat_id)
            text, kb = self.panel(chat_id)
            reply(text, kb)
            return
        self.run_admin_command(user, cmd, args, chat_id, reply)

    # ---------- личный чат с администратором ----------
    def on_private(self, msg: dict) -> None:
        user = msg.get("from") or {}
        uid = user.get("id")
        text = msg.get("text") or ""
        cmd = parse_command(text, msg.get("entities") or [], self.username) if text else None
        if cmd is None:
            pend = self._pending.pop(uid, None)
            if pend and time.time() - pend[2] < 900 and self.is_admin(pend[1], uid):
                self.run_admin_command(user, pend[0], text, pend[1],
                                       lambda t, markup=None: self.send(uid, t, markup=markup))
                return
            self.send(uid, "Откройте панель управления: /panel. Список команд: /help.")
            return
        if not cmd[0]:
            return
        self._pending.pop(uid, None)
        name, args = cmd
        if name in ("start", "panel"):
            self.show_picker_or_panel(uid)
            return
        if name == "help":
            self.send(uid, ADMIN_HELP)
            return
        if name not in ADMIN_COMMANDS and name != "rules":
            return
        chat_id = self.db.get_session(uid)
        if not chat_id or not self.is_admin(chat_id, uid):
            self.show_picker_or_panel(uid)
            return
        if name == "rules":
            self.send_rules(uid, self.db.get_chat(chat_id), reminder=False)
            return
        self.run_admin_command(user, name, args, chat_id, lambda t, markup=None: self.send(uid, t, markup=markup))

    def show_picker_or_panel(self, uid: int) -> None:
        chats = self.admin_chats(uid)
        if not chats:
            self.send(uid, PRIVATE_NO_CHATS)
            return
        if len(chats) == 1:
            self.db.set_session(uid, chats[0]["chat_id"])
            text, kb = self.panel(chats[0]["chat_id"])
            self.send(uid, text, markup=kb)
            return
        self.send(uid, "Выберите чат, которым хотите управлять:", markup=self.picker(chats))

    @staticmethod
    def picker(chats) -> dict:
        return {"inline_keyboard": [[{"text": (c["title"] or str(c["chat_id"]))[:40],
                                      "callback_data": f"sel:{c['chat_id']}"}] for c in chats]}

    def panel(self, chat_id: int) -> tuple[str, dict]:
        r = self.db.get_chat(chat_id)
        onoff = lambda v: "вкл" if v else "выкл"
        text = (f"⚙️ Управление чатом «{r['title'] or chat_id}»\n\n"
                f"Режим: {'удалять нарушения' if r['mode'] == 'delete' else 'только запись (ничего не удаляю)'}\n"
                f"Предупреждения в чате: {onoff(r['notify'])}\n"
                f"Проверять и сообщения админов: {onoff(r['test_mode'])}\n"
                f"Правила напоминаются каждые {r['interval_msgs']} сообщений (в счётчике {r['msg_counter']})\n\n"
                "Тексты (правила, слова, сайты) меняются командами — список: /help. "
                "Здесь, в личке, команды относятся к этому чату.")
        iv = r["interval_msgs"]
        kb = {"inline_keyboard": [
            [{"text": "Режим: " + ("удалять ✓" if r["mode"] == "delete" else "только лог ✓"), "callback_data": "t:mode"}],
            [{"text": "Предупреждения: " + onoff(r["notify"]), "callback_data": "t:notify"}],
            [{"text": "Проверка админов: " + onoff(r["test_mode"]), "callback_data": "t:admins"}],
            [{"text": ("✓ " if iv == n else "") + str(n), "callback_data": f"i:{n}"} for n in (25, 50, 100, 200)],
            [{"text": "Статистика", "callback_data": "s:stats"}, {"text": "Правила", "callback_data": "s:rules"},
             {"text": "Слова", "callback_data": "s:words"}],
            [{"text": "Статус бота", "callback_data": "s:status"}, {"text": "Команды", "callback_data": "s:help"}],
            [{"text": "Сменить чат", "callback_data": "s:chats"}],
        ]}
        return text, kb

    def on_callback(self, cb: dict) -> None:
        uid, data = cb["from"]["id"], cb.get("data", "")
        msg = cb.get("message") or {}
        pm_chat = (msg.get("chat") or {}).get("id")
        answer = lambda text="": self.api.call("answerCallbackQuery", {"callback_query_id": cb["id"], "text": text})
        if pm_chat != uid:           # панель работает только в личке
            answer()
            return
        kind, _, arg = data.partition(":")
        if kind == "sel":
            chat_id = int(arg)
            if not self.is_admin(chat_id, uid):
                answer("Вы не администратор этого чата")
                return
            self.db.set_session(uid, chat_id)
            self.show_panel_in(msg, chat_id)
            answer()
            return
        chat_id = self.db.get_session(uid)
        if not chat_id or not self.is_admin(chat_id, uid):
            answer("Сначала выберите чат: /panel")
            return
        row = self.db.get_chat(chat_id)
        if kind == "t":
            if arg == "mode":
                self.db.set_chat(chat_id, mode="log" if row["mode"] == "delete" else "delete")
            elif arg == "notify":
                self.db.set_chat(chat_id, notify=int(not row["notify"]))
            elif arg == "admins":
                self.db.set_chat(chat_id, test_mode=int(not row["test_mode"]))
            self.show_panel_in(msg, chat_id)
            answer("Готово")
        elif kind == "set":
            what, _, val = arg.partition(":")
            if what in CHOICES and val in CHOICES[what]:
                self.run_admin_command(cb["from"], what, val, chat_id,
                                       lambda t, markup=None: self.send(uid, t))
                self.show_panel_in(msg, chat_id)
            answer("Готово")
        elif kind == "i" and arg.isdigit():
            self.db.set_chat(chat_id, interval_msgs=int(arg), msg_counter=0)
            self.show_panel_in(msg, chat_id)
            answer(f"Правила каждые {arg} сообщений")
        elif kind == "s":
            answer()
            if arg == "chats":
                self.show_picker_or_panel(uid)
            elif arg == "help":
                self.send(uid, ADMIN_HELP)
            elif arg == "rules":
                self.send_rules(uid, row, reminder=False)
            else:
                self.run_admin_command(cb["from"], arg, "", chat_id, lambda t, markup=None: self.send(uid, t))
        else:
            answer()

    def show_panel_in(self, msg: dict, chat_id: int) -> None:
        text, kb = self.panel(chat_id)
        try:
            self.api.call("editMessageText", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                                              "text": text, "reply_markup": kb})
        except TelegramError as e:
            if "not modified" not in e.description:
                log.warning("editMessageText: %s", e)

    # ---------- выполнение административных команд ----------
    def run_admin_command(self, user: dict, cmd: str, args: str, chat_id: int, reply) -> None:
        row = self.db.get_chat(chat_id)
        args = args.strip()
        if not args and cmd in PROMPTS:
            if user.get("id"):
                self._pending[user["id"]] = (cmd, chat_id, time.time())
            reply(PROMPTS[cmd])
            return
        if not args and cmd in CHOICES:
            opts = CHOICES[cmd]
            reply(f"Выберите значение для /{cmd}:", {"inline_keyboard": [[
                {"text": o, "callback_data": f"set:{cmd}:{o}"} for o in opts]]})
            return
        if cmd == "status":
            try:
                m = self.api.call("getChatMember", {"chat_id": chat_id, "user_id": self.me_id})
                if m["status"] == "administrator":
                    rights = "✅ могу удалять сообщения" if m.get("can_delete_messages") else \
                        "❌ я админ, но без права «Удаление сообщений»"
                else:
                    rights = f"❌ я не администратор (статус: {m['status']})"
            except TelegramError as e:
                rights = f"ошибка проверки: {e.description}"
            reply(f"Состояние бота в чате «{row['title']}»\nПрава: {rights}\n"
                  f"Режим: {row['mode']}\n"
                  f"Напоминание правил: каждые {row['interval_msgs']} сообщений (сейчас в счётчике {row['msg_counter']})\n"
                  f"Предупреждения: {'вкл' if row['notify'] else 'выкл'}\n"
                  f"Проверка сообщений админов: {'вкл' if row['test_mode'] else 'выкл'}\n"
                  f"Свои слова: {len(self.db.words(chat_id))}, разрешённых доменов: {len(self.db.domains(chat_id))}")
        elif cmd == "stats":
            days = int(args) if args.isdigit() and 1 <= int(args) <= 365 else 7
            s = self.db.stats(chat_id, days)
            kinds = ", ".join(f"{KIND_TITLES.get(k, k)}: {n}" for k, n in s["by_kind"].items()) or "нет"
            acts = ", ".join(f"{k}: {n}" for k, n in s["by_action"].items()) or "нет"
            top = ", ".join(f"{u} ({n})" for u, n in s["top"]) or "нет"
            share = f"{100 * s['total'] / s['messages']:.1f}%" if s["messages"] else "—"
            reply(f"Статистика за {days} дн. (UTC)\nСообщений: {s['messages']}\nНарушений: {s['total']} "
                  f"(доля {share})\nПо типам: {kinds}\nДействия: {acts}\nНапоминаний правил: {s['reminders']}\n"
                  f"Чаще всего: {top}")
        elif cmd == "check":
            if not args:
                reply("Использование: /check текст — покажу, сработает ли модерация, ничего не удаляя.")
                return
            v = self.mod.check(chat_id, 0, args, [], self.db.words(chat_id), self.db.domains(chat_id), record=False)
            reply("✅ Нарушений не найдено." if not v else f"🚫 Сработало: {KIND_TITLES[v.kind]} ({v.detail})")
        elif cmd == "setrules":
            lines = rules_lines(args)[:20]
            self.db.set_chat(chat_id, rules_text="\n".join(lines))
            reply(f"Правила заменены, пунктов: {len(lines)}.\n\n" + format_rules("\n".join(lines)))
        elif cmd == "addrule":
            lines = rules_lines(row["rules_text"])
            if len(lines) >= 20:
                reply("Уже 20 правил — это максимум. Удалите лишнее: /delrule номер")
                return
            lines.append(re.sub(r"^\s*\d+[.)]\s*", "", args)[:300])
            self.db.set_chat(chat_id, rules_text="\n".join(lines))
            reply(f"Добавлено правило №{len(lines)}.\n\n" + format_rules("\n".join(lines)))
        elif cmd == "delrule":
            lines = rules_lines(row["rules_text"])
            if not (args.isdigit() and 1 <= int(args) <= len(lines)):
                reply(f"Укажите номер правила от 1 до {len(lines)}.\n\n" + format_rules(row["rules_text"]))
                return
            if len(lines) == 1:
                reply("Это единственное правило. Замените его через /setrules.")
                return
            removed = lines.pop(int(args) - 1)
            self.db.set_chat(chat_id, rules_text="\n".join(lines))
            reply(f"Удалено: {removed}\n\n" + format_rules("\n".join(lines)))
        elif cmd == "interval":
            if not (args.isdigit() and 2 <= int(args) <= 10000):
                reply("Использование: /interval N, где N от 2 до 10000.")
                return
            self.db.set_chat(chat_id, interval_msgs=int(args), msg_counter=0)
            reply(f"Правила будут напоминаться каждые {int(args)} сообщений.")
        elif cmd in ("mode", "notify", "testmode"):
            opts = {"mode": ("delete", "log"), "notify": ("on", "off"), "testmode": ("on", "off")}[cmd]
            arg = args.lower()
            if arg not in opts:
                reply(f"Использование: /{cmd} {'|'.join(opts)}")
                return
            if cmd == "mode":
                self.db.set_chat(chat_id, mode=arg)
            else:
                self.db.set_chat(chat_id, **{"notify" if cmd == "notify" else "test_mode": int(arg == "on")})
            reply(f"Готово: {cmd} = {arg}")
        elif cmd in ("addword", "delword"):
            words = [normalize_word(w) for w in re.split(r"[,\n]", args) if w.strip()]
            if not words:
                reply(f"Использование: /{cmd} слово[, слово]")
                return
            if cmd == "addword":
                if any(len(w) < 3 for w in words):
                    reply("Слово должно быть не короче 3 символов.")
                    return
                n = sum(self.db.add_word(chat_id, w, user.get("id")) for w in words)
                reply(f"Добавлено слов: {n}. Слово срабатывает на начало любого слова в тексте.")
            else:
                reply(f"Удалено слов: {sum(self.db.del_word(chat_id, w) for w in words)}")
        elif cmd == "words":
            w = self.db.words(chat_id)
            reply("Свои запрещённые слова: " + (", ".join(w) if w else "нет") + "\n(Базовый список встроен в бота.)")
        elif cmd in ("allowdomain", "disallowdomain"):
            d = normalize_word(re.sub(r"(?i)^(?:https?://)?(?:www\.)?", "", args)).split("/")[0]
            if not d or "." not in d:
                reply(f"Использование: /{cmd} example.com")
                return
            ok = self.db.add_domain(chat_id, d) if cmd == "allowdomain" else self.db.del_domain(chat_id, d)
            reply((("Разрешён домен " if cmd == "allowdomain" else "Убран домен ") + d) if ok
                  else "Ничего не изменилось (уже так).")
        elif cmd == "domains":
            d = self.db.domains(chat_id)
            reply("Разрешённые домены: " + (", ".join(d) if d else "нет"))


def main() -> None:
    cfg = Config.from_env()
    logging.basicConfig(level=cfg.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    bot = ModeratorBot(TelegramAPI(cfg.token, cfg.api_base), Database(cfg.db_path, cfg.default_interval), cfg)
    bot.run()


if __name__ == "__main__":
    main()
