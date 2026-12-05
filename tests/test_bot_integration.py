"""Интеграционные тесты: настоящий клиент и бот общаются с поддельным Telegram по HTTP."""
import os, sys, tempfile, threading, time, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import ModeratorBot
from config import Config
from db import Database
from telegram_api import TelegramAPI
from tests.fake_telegram import FakeTelegram, BOT_NAME

CHAT = -5001
ADMIN, USER = 100, 200
_mid = [0]


def msg(text, user=USER, entities=None, chat=CHAT, **extra):
    _mid[0] += 1
    m = {"message_id": _mid[0], "chat": {"id": chat, "type": "supergroup", "title": "Тест"},
         "from": {"id": user, "first_name": "U%d" % user, "username": "user%d" % user}, "date": 0, "text": text}
    if entities is None and text.startswith("/"):
        n = len(text.split()[0]); entities = [{"type": "bot_command", "offset": 0, "length": n}]
    if entities: m["entities"] = entities
    m.update(extra)
    return {"update_id": _mid[0], "message": m}


class Base(unittest.TestCase):
    def setUp(self):
        self.tg = FakeTelegram()
        self.dbfile = tempfile.mktemp(suffix=".db")
        cfg = Config(token="T", db_path=self.dbfile, api_base=self.tg.url, warn_ttl=0, flood_max=5, flood_window=10)
        self.db = Database(self.dbfile, 100)
        self.bot = ModeratorBot(TelegramAPI("T", self.tg.url), self.db, cfg)
        self.bot.me_id, self.bot.username = 999, BOT_NAME

    def tearDown(self):
        self.tg.server.shutdown(); self.tg.server.server_close(); self.db.conn.close()
        if os.path.exists(self.dbfile): os.remove(self.dbfile)

    def send(self, *a, **k):
        u = msg(*a, **k); self.bot.handle_update(u); return u["message"]["message_id"]


class Moderation(Base):
    def test_violation_deleted_and_logged(self):
        mid = self.send("заходи на spam-site.ru")
        self.assertEqual(self.tg.deleted(), [mid])
        self.assertTrue(any("ссылки запрещены" in t for t in self.tg.sent()))
        self.assertEqual(self.db.stats(CHAT)["by_kind"], {"link": 1})

    def test_clean_message_untouched(self):
        self.send("всем привет")
        self.assertEqual(self.tg.deleted(), [])
        self.assertEqual(self.tg.sent(), [])

    def test_admin_checked_by_default(self):
        mid = self.send("https://spam.ru", user=ADMIN)
        self.assertIn(mid, self.tg.deleted())

    def test_admin_exempt_when_filter_off(self):
        self.send("/testmode off", user=ADMIN); self.tg.reset()
        self.send("https://spam.ru", user=ADMIN)
        self.assertEqual(self.tg.deleted(), [])

    def test_log_mode_does_not_delete(self):
        self.send("/mode log", user=ADMIN); self.tg.reset()
        self.send("https://spam.ru")
        self.assertEqual(self.tg.deleted(), [])
        self.assertEqual(self.db.stats(CHAT)["by_action"], {"logged": 1})

    def test_no_rights_reported_once(self):
        self.tg.bot_can_delete = False
        self.send("https://a.ru"); self.send("https://b.ru")
        self.assertEqual(self.db.stats(CHAT)["by_action"], {"delete_failed": 2})
        self.assertEqual(sum("Не могу удалить" in t for t in self.tg.sent()), 1)

    def test_warning_throttled(self):
        for i in range(3): self.send(f"https://a{i}.ru")
        self.assertEqual(sum("сообщение удалено" in t for t in self.tg.sent()), 1)

    def test_notify_off(self):
        self.send("/notify off", user=ADMIN); self.tg.reset()
        self.send("https://a.ru")
        self.assertEqual(len(self.tg.deleted()), 1)
        self.assertEqual(self.tg.sent(), [])

    def test_edited_message_checked(self):
        u = msg("нормальный текст"); self.bot.handle_update(u)
        m = dict(u["message"], text="теперь тут https://spam.ru")
        self.bot.handle_update({"update_id": 1, "edited_message": m})
        self.assertEqual(self.tg.deleted(), [m["message_id"]])

    def test_caption_checked(self):
        m = msg("x")["message"]; del m["text"]; m["caption"] = "купи на casino.ru"
        self.bot.handle_update({"update_id": 2, "message": m})
        self.assertEqual(self.tg.deleted(), [m["message_id"]])

    def test_flood_deleted(self):
        for i in range(8): self.send(f"сообщение номер {i}")
        self.assertEqual(self.db.stats(CHAT)["by_kind"], {"flood": 3})

    def test_private_chat_ignored_for_moderation(self):
        u = msg("https://spam.ru", chat=77); u["message"]["chat"]["type"] = "private"
        self.bot.handle_update(u)
        self.assertEqual(self.tg.deleted(), [])


class Reminder(Base):
    def test_rules_every_100_messages(self):
        # разные пользователи, чтобы не сработал флуд
        for i in range(250): self.send(f"обычное сообщение {i}", user=300 + i)
        rules = [t for t in self.tg.sent() if "Правила чата" in t]
        self.assertEqual(len(rules), 2)
        self.assertEqual(self.db.stats(CHAT)["reminders"], 2)
        self.assertEqual(self.db.get_chat(CHAT)["msg_counter"], 50)

    def test_exact_boundary(self):
        for i in range(99): self.send(f"m{i}", user=300 + i)
        self.assertFalse([t for t in self.tg.sent() if "Правила" in t])
        self.send("m99", user=999)
        self.assertEqual(len([t for t in self.tg.sent() if "Правила" in t]), 1)

    def test_deleted_messages_count_too(self):
        for i in range(100): self.send(f"https://s{i}.ru", user=300 + i)
        self.assertEqual(len([t for t in self.tg.sent() if "Правила" in t]), 1)

    def test_previous_reminder_deleted(self):
        self.send("/interval 5", user=ADMIN)
        for i in range(10): self.send(f"m{i}", user=300 + i)
        self.assertEqual(len([t for t in self.tg.sent() if "Правила чата" in t]), 2)
        self.assertEqual(len(self.tg.deleted()), 2)   # команда /interval и старое напоминание убрано

    def test_custom_rules(self):
        self.send("/setrules Не обсуждаем политику", user=ADMIN)
        self.send("/rules")
        self.assertTrue(any("Не обсуждаем политику" in t for t in self.tg.sent()))

    def test_commands_not_counted(self):
        self.send("/rules"); self.send("/help")
        self.assertEqual(self.db.get_chat(CHAT)["msg_counter"], 0)


class Commands(Base):
    def test_admin_only_and_not_revealed(self):
        self.send("/addword тест", user=USER)
        self.send("/panel", user=USER); self.send("/help", user=USER)
        self.assertEqual(self.db.words(CHAT), [])
        self.assertEqual(len(self.tg.sent()), 1)                 # только публичная справка на /help
        self.assertNotIn("addword", self.tg.sent()[0])

    def test_add_del_word_and_effect(self):
        self.send("/addword Домашк, Экзамен", user=ADMIN)
        self.assertEqual(self.db.words(CHAT), ["домашк", "экзамен"])
        mid = self.send("кто сделал домашку")
        self.assertIn(mid, self.tg.deleted())
        self.send("/delword домашк", user=ADMIN)
        self.assertEqual(self.db.words(CHAT), ["экзамен"])

    def test_allowdomain(self):
        self.send("/allowdomain https://www.GitHub.com/", user=ADMIN)
        self.assertEqual(self.db.domains(CHAT), ["github.com"])
        self.tg.reset()
        self.send("смотри https://github.com/x")
        self.assertEqual(self.tg.deleted(), [])

    def test_interval_validation(self):
        self.send("/interval 1", user=ADMIN)
        self.assertEqual(self.db.get_chat(CHAT)["interval_msgs"], 100)
        self.send("/interval 7", user=ADMIN)
        self.assertEqual(self.db.get_chat(CHAT)["interval_msgs"], 7)

    def test_check_dry_run(self):
        a = self.send("/check заработок на дому", user=ADMIN)
        self.assertIn("спам", self.tg.sent_to(ADMIN)[-1])
        b = self.send("/check привет всем", user=ADMIN)
        self.assertIn("Нарушений не найдено", self.tg.sent_to(ADMIN)[-1])
        self.assertEqual(self.tg.deleted(), [a, b])            # удалены только сами команды

    def test_status_reports_rights(self):
        self.send("/status", user=ADMIN)
        self.assertIn("могу удалять", self.tg.sent_to(ADMIN)[-1])
        self.tg.bot_can_delete = False
        self.send("/status", user=ADMIN)
        self.assertIn("без права", self.tg.sent_to(ADMIN)[-1])

    def test_stats(self):
        self.send("https://a.ru"); self.send("привет", user=201)
        self.send("/stats", user=ADMIN)
        t = self.tg.sent_to(ADMIN)[-1]
        self.assertIn("Нарушений: 1", t); self.assertIn("ссылки запрещены: 1", t)

    def test_command_for_other_bot_ignored(self):
        self.send("/rules@another_bot")
        self.assertEqual(self.tg.sent(), [])
        self.send(f"/rules@{BOT_NAME}")
        self.assertEqual(len(self.tg.sent()), 1)

    def test_greeting_on_join(self):
        self.bot.handle_update({"update_id": 5, "my_chat_member": {
            "chat": {"id": CHAT, "type": "group", "title": "T"}, "new_chat_member": {"status": "member"}}})
        self.assertIn("бот-модератор", self.tg.sent()[-1])

    def test_greeting_only_once(self):
        def ev(old, new): return {"update_id": 5, "my_chat_member": {"chat": {"id": CHAT, "type": "supergroup", "title": "T"},
                                  "old_chat_member": {"status": old}, "new_chat_member": {"status": new}}}
        for old, new in [("left", "member"), ("member", "administrator"), ("administrator", "administrator"),
                         ("administrator", "administrator")]:
            self.bot.handle_update(ev(old, new))
        self.assertEqual(len(self.tg.sent()), 1)
        self.bot.handle_update(ev("administrator", "left")); self.bot.handle_update(ev("left", "member"))
        self.assertEqual(len(self.tg.sent()), 2)             # после удаления и повторного добавления — снова


class AdminControl(Base):
    def test_command_deleted_and_reply_goes_to_dm(self):
        mid = self.send("/status", user=ADMIN)
        self.assertEqual(self.tg.deleted(), [mid])
        self.assertEqual(len(self.tg.sent_to(ADMIN)), 1)
        self.assertEqual(self.tg.sent_to(CHAT), [])

    def test_fallback_to_group_when_dm_blocked(self):
        self.tg.blocked_dm.add(ADMIN)
        self.send("/words", user=ADMIN)
        g = self.tg.sent_to(CHAT)
        self.assertEqual(len(g), 1); self.assertIn("нажмите Start", g[0])

    def test_panel_in_group_opens_dm_panel_with_buttons(self):
        self.send("/panel", user=ADMIN)
        sent = [p for m, p in self.tg.calls if m == "sendMessage" and p["chat_id"] == ADMIN]
        self.assertEqual(len(sent), 1)
        self.assertIn("Управление чатом", sent[0]["text"])
        self.assertTrue(sent[0]["reply_markup"]["inline_keyboard"])
        self.assertEqual(self.db.get_session(ADMIN), CHAT)

    def dm(self, text, user=ADMIN):
        u = msg(text, user=user, chat=user); u["message"]["chat"]["type"] = "private"
        self.bot.handle_update(u)

    def cb(self, data, user=ADMIN):
        self.bot.handle_update({"update_id": 9, "callback_query": {"id": "c1", "from": {"id": user}, "data": data,
                                "message": {"message_id": 5, "chat": {"id": user, "type": "private"}}}})

    def test_private_start_selects_only_chat(self):
        self.send("привет")                                  # чат появился в базе
        self.dm("/start")
        self.assertIn("Управление чатом", self.tg.sent_to(ADMIN)[-1])
        self.assertEqual(self.db.get_session(ADMIN), CHAT)

    def test_private_start_without_chats_explains(self):
        self.dm("/start", user=ADMIN)
        self.assertIn("Добавьте меня в группу", self.tg.sent_to(ADMIN)[-1])

    def test_private_non_admin_gets_nothing(self):
        self.send("привет")
        self.dm("/start", user=USER)
        self.assertIn("Добавьте меня в группу", self.tg.sent_to(USER)[-1])
        self.dm("/addword слово", user=USER)
        self.assertEqual(self.db.words(CHAT), [])

    def test_private_commands_apply_to_selected_chat(self):
        self.send("привет"); self.dm("/start")
        self.dm("/addword Домашк")
        self.assertEqual(self.db.words(CHAT), ["домашк"])
        self.dm("/help")
        self.assertIn("/addword", self.tg.sent_to(ADMIN)[-1])

    def test_picker_for_several_chats(self):
        self.send("привет"); self.send("привет", chat=-6002)
        self.dm("/panel")
        kb = [p for m, p in self.tg.calls if m == "sendMessage" and p["chat_id"] == ADMIN][-1]["reply_markup"]
        self.assertEqual(len(kb["inline_keyboard"]), 2)
        self.cb(f"sel:{-6002}")
        self.assertEqual(self.db.get_session(ADMIN), -6002)

    def test_buttons_toggle_settings(self):
        self.send("привет"); self.dm("/start")
        self.cb("t:mode"); self.assertEqual(self.db.get_chat(CHAT)["mode"], "log")
        self.cb("t:notify"); self.assertEqual(self.db.get_chat(CHAT)["notify"], 0)
        self.cb("t:admins"); self.assertEqual(self.db.get_chat(CHAT)["test_mode"], 0)
        self.cb("i:50"); self.assertEqual(self.db.get_chat(CHAT)["interval_msgs"], 50)
        self.assertEqual(len(self.tg.called("editMessageText")), 4)

    def test_buttons_refused_for_non_admin(self):
        self.send("привет"); self.dm("/start")
        self.db.set_session(USER, CHAT)
        self.cb("t:mode", user=USER)
        self.assertEqual(self.db.get_chat(CHAT)["mode"], "delete")

    def test_stats_button_sends_stats(self):
        self.send("привет"); self.dm("/start"); self.cb("s:stats")
        self.assertIn("Статистика", self.tg.sent_to(ADMIN)[-1])

    def test_command_menu_hidden_from_regular_users(self):
        self.bot.setup_commands()
        by_scope = {p["scope"]["type"]: [c["command"] for c in p["commands"]] for p in self.tg.called("setMyCommands")}
        self.assertEqual(by_scope["default"], ["rules", "help"])
        self.assertIn("addword", by_scope["all_chat_administrators"])
        self.assertNotIn("addword", by_scope["default"])


class Round3(Base):
    """Исправления по результатам проверки в тестовом чате."""
    def dm(self, text, user=ADMIN):
        u = msg(text, user=user, chat=user); u["message"]["chat"]["type"] = "private"
        self.bot.handle_update(u)

    def cb(self, data, user=ADMIN):
        self.bot.handle_update({"update_id": 9, "callback_query": {"id": "c1", "from": {"id": user}, "data": data,
                                "message": {"message_id": 5, "chat": {"id": user, "type": "private"}}}})

    def ev(self, old, new):
        return {"update_id": 5, "my_chat_member": {"chat": {"id": CHAT, "type": "supergroup", "title": "T"},
                "old_chat_member": {"status": old}, "new_chat_member": {"status": new}}}

    def test_glued_profanity_caught(self):
        for t in ("Идинахуйдолбаебебанный", "иди на хуй долбаеб", "ИДИНАХУЙ"):
            self.tg.reset(); mid = self.send(t)
            self.assertEqual(self.tg.deleted(), [mid], t)

    def test_no_false_positives_on_normal_words(self):
        for t in ("небанальный вопрос", "хлебал суп", "потребуется помощь", "лебедь и скребок", "Привет, как дела"):
            self.tg.reset(); self.send(t)
            self.assertEqual(self.tg.deleted(), [], t)

    def test_duplicates_leave_no_copies(self):
        ids = [self.send("одинаковое длинное сообщение") for _ in range(3)]
        self.assertEqual(sorted(self.tg.deleted()), sorted(ids))
        more = self.send("одинаковое длинное сообщение")            # четвёртая копия тоже удаляется
        self.assertIn(more, self.tg.deleted())

    def test_no_greeting_on_promotion_to_admin(self):
        self.bot.handle_update(self.ev("left", "member"))
        n = len(self.tg.sent())
        self.bot.handle_update(self.ev("member", "administrator"))
        self.bot.handle_update(self.ev("administrator", "administrator"))
        self.assertEqual(len(self.tg.sent()), n)

    def test_no_greeting_when_added_directly_as_admin(self):
        self.bot.handle_update(self.ev("left", "administrator"))
        self.assertEqual(self.tg.sent(), [])

    def test_group_to_supergroup_migration_keeps_settings(self):
        self.send("/addword тест", user=ADMIN)
        self.db.set_chat(CHAT, greeted=1)
        self.bot.handle_update({"update_id": 7, "message": {"message_id": 1, "chat": {"id": CHAT, "type": "group", "title": "T"},
                                "migrate_to_chat_id": -9009, "date": 0}})
        self.assertIsNone(self.db.get_chat(CHAT))
        self.assertEqual(self.db.words(-9009), ["тест"])
        self.assertEqual(self.db.get_chat(-9009)["greeted"], 1)

    def test_addrule_appends_as_next_point(self):
        self.send("привет"); self.dm("/start")
        self.dm("/addrule Не обсуждать оценки")
        from bot import format_rules
        rules = format_rules(self.db.get_chat(CHAT)["rules_text"])
        self.assertIn("1. Без спама", rules)
        self.assertIn("5. Уважайте друг друга.", rules)
        self.assertIn("6. Не обсуждать оценки", rules)

    def test_addrule_keeps_numbering_when_user_types_number(self):
        self.send("привет"); self.dm("/start")
        self.dm("/addrule 9. Новое правило")
        from bot import format_rules
        self.assertIn("6. Новое правило", format_rules(self.db.get_chat(CHAT)["rules_text"]))

    def test_delrule_and_setrules(self):
        self.send("привет"); self.dm("/start")
        self.dm("/delrule 2")
        from bot import format_rules
        r = format_rules(self.db.get_chat(CHAT)["rules_text"])
        self.assertNotIn("ссылок", r); self.assertIn("2. Без мата", r)
        self.dm("/setrules Раз\nДва")
        self.assertEqual(format_rules(self.db.get_chat(CHAT)["rules_text"]), "1. Раз\n2. Два")

    def test_command_without_argument_asks_for_it(self):
        self.send("привет"); self.dm("/start")
        self.dm("/addword")
        self.assertEqual(self.db.words(CHAT), [])
        self.assertIn("через запятую", self.tg.sent_to(ADMIN)[-1])
        self.dm("Домашк")                                        # следующее сообщение — аргумент
        self.assertEqual(self.db.words(CHAT), ["домашк"])

    def test_check_command_waits_for_link(self):
        self.send("привет"); self.dm("/start")
        self.dm("/check")
        self.assertEqual(self.db.stats(CHAT)["total"], 0)
        self.dm("https://spam.ru")
        self.assertIn("ссылки запрещены", self.tg.sent_to(ADMIN)[-1])

    def test_choice_buttons_for_mode(self):
        self.send("привет"); self.dm("/start")
        self.dm("/mode")
        kb = [p for m, p in self.tg.calls if m == "sendMessage" and p["chat_id"] == ADMIN][-1]["reply_markup"]
        self.assertTrue(kb["inline_keyboard"])
        self.cb("set:mode:log")
        self.assertEqual(self.db.get_chat(CHAT)["mode"], "log")


class Migration(unittest.TestCase):
    def test_old_database_upgraded(self):
        import sqlite3
        path = tempfile.mktemp(suffix=".db"); c = sqlite3.connect(path)
        c.executescript("""CREATE TABLE chats (chat_id INTEGER PRIMARY KEY, title TEXT, rules_text TEXT,
            interval_msgs INTEGER NOT NULL DEFAULT 100, mode TEXT NOT NULL DEFAULT 'delete', notify INTEGER NOT NULL DEFAULT 1,
            test_mode INTEGER NOT NULL DEFAULT 0, msg_counter INTEGER NOT NULL DEFAULT 0, last_rules_msg INTEGER, added_at TEXT NOT NULL);
            INSERT INTO chats (chat_id, title, added_at) VALUES (-1, 'old', '2026-12-05');""")
        c.commit(); c.close()
        db = Database(path, 100); r = db.get_chat(-1)
        self.assertEqual((r["test_mode"], r["greeted"]), (1, 0))
        db.conn.close(); Database(path, 100).conn.close(); os.remove(path)


class LongPolling(Base):
    def test_run_loop_processes_updates(self):
        self.tg.updates = [msg("https://spam.ru"), msg("привет", user=201)]
        t = threading.Thread(target=self.bot.run, daemon=True); t.start()
        for _ in range(50):
            if self.tg.deleted(): break
            time.sleep(0.1)
        self.assertEqual(len(self.tg.deleted()), 1)
        offsets = [p.get("offset") for m, p in self.tg.calls if m == "getUpdates"]
        self.assertIn(max(u for u in offsets if u), offsets)   # offset подтверждается


if __name__ == "__main__":
    unittest.main()
