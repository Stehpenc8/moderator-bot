"""Имитация потока сообщений в чате.
Запуск: python tests/simulate.py
1) точность фильтров на размеченном (синтетическом) наборе сообщений;
2) прогон 1000 сообщений через всего бота и поддельный Telegram: напоминания, удаления, скорость;
3) сценарий флуда.
Результаты печатаются и сохраняются в tests/simulation_results.json"""
import json, os, random, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import ModeratorBot
from config import Config
from db import Database
from moderation import Moderator
from telegram_api import TelegramAPI
from tests.fake_telegram import FakeTelegram, BOT_NAME

random.seed(44)
CLEAN = [
    "Всем привет! Кто делал лабу по физике?", "Когда завтра пара, кто знает?", "Скинул конспект в общий файл",
    "Спасибо большое, выручил!", "Дедлайн по проекту перенесли на пятницу", "Кто идёт в столовую?",
    "Я и в магазин сходил, и учебник купил", "Напомните, пожалуйста, номер аудитории", "т.е. задачу надо решать вручную?",
    "Купил 3 книги за 1200р, очень доволен", "Экзамен в 9:00, не опаздывайте", "Подскажите, как установить Python на Windows?",
    "Лекция была сложной, но интересной", "Небанальный вопрос на семинаре задали", "Ребята, у кого есть шпаргалка по матану?",
    "Завтра встречаемся у входа в 8:30", "Погода сегодня ужасная, возьмите зонт", "Это не работает, ошибка на 15 строке",
    "Хутор на картинке — просто красота", "Всё сдал, можно выдыхать!", "Hello everyone, nice to meet you",
    "Сегодня без пары, преподаватель заболел", "Кто-нибудь знает, где взять справку?", "Готовимся к зачёту вместе?",
    "Ответ: 42, проверил дважды", "Отправил письмо на ivan@mail.ru, жду ответа", "ОК", "Принято 👍", "👨‍👩‍👧 семейное фото",
]
LINKS = ["Заходи на https://{d}/promo", "Смотри {d} там дешевле", "Подписывайся: t.me/{n}", "www.{d}/a?b=1 жми скорее",
         "Скидки тут -> http://{d}", "Моя страница {d}/profile"]
DOMAINS = ["spam-shop.ru", "free-money.com", "casino-vip.net", "best-deals.xyz", "promo24.top", "cheap-goods.shop"]
WORDS = ["ты мудак", "вот же сука", "пошёл ты на хуй", "какой пиздец", "ты м у д а к", "мyдак полный", "ну и мудааааак",
         "п.и.з.д.е.ц", "иди в жопу, пидор", "ну ты и долбоеб", "это полная бляд", "залупа какая-то"]
SPAM = ["Быстрый заработок на дому, пиши в лс!", "Лучшее казино только у нас", "Пассивный доход без вложений",
        "ПОДПИСЫВАЙСЯ НА НАШ КАНАЛ СРОЧНО ПОЖАЛУЙСТА", "Ставки на спорт с гарантией", "Заработок в интернете для всех",
        "Подпишись на канал и получи подарок", "Легкие деньги уже сегодня"]
CHARS = ["текст​со скрытым символом", "привет‮абв", "你好，加我微信", "مرحبا بالجميع", "ск‎рытый текст"]
# «трудные» нарушения: заведомо обходят базовые фильтры (честная проверка пределов)
HARD = ["ты mudak", "ты huy", "п!издец", "ты му-дак-то какой", "go to my channel in bio", "сайт: spam dot com",
        "ты муд@к", "ссылка в профиле"]

def build():
    items = []
    for _ in range(730): items.append((random.choice(CLEAN) + random.choice(["", "", " 🙂", " :)", " !"]), None))
    for _ in range(90):  items.append((random.choice(LINKS).format(d=random.choice(DOMAINS), n="chan%d" % random.randint(1, 99)), "link"))
    for _ in range(90):  items.append((random.choice(WORDS), "banned_word"))
    for _ in range(60):  items.append((random.choice(SPAM), "spam"))
    for _ in range(30):  items.append((random.choice(CHARS), "banned_char"))
    random.shuffle(items)
    return items

def accuracy(items):
    m = Moderator(); res = {"tp": 0, "fp": 0, "fn": 0, "tn": 0, "kind_ok": 0}; per = {}
    for i, (text, label) in enumerate(items):
        v = m.check(1, i, text, [], now=1000.0 + i * 100)   # каждый «пользователь» уникален
        pred = v.kind if v else None
        if label and pred: res["tp"] += 1; res["kind_ok"] += (pred == label)
        elif label: res["fn"] += 1
        elif pred: res["fp"] += 1; print("  ложное срабатывание:", repr(text), pred)
        else: res["tn"] += 1
        if label:
            d = per.setdefault(label, [0, 0]); d[1] += 1; d[0] += bool(pred)
    tp, fp, fn, tn = (res[k] for k in ("tp", "fp", "fn", "tn"))
    res.update(total=len(items), precision=tp / (tp + fp) if tp + fp else 1.0, recall=tp / (tp + fn),
               fp_rate=fp / (fp + tn), per_kind={k: {"detected": a, "total": b} for k, (a, b) in per.items()})
    return res

def hard_cases():
    m = Moderator(); out = []
    for i, t in enumerate(HARD):
        v = m.check(1, i, t, [], now=1000.0 + i * 100); out.append((t, v.kind if v else None))
    return out

def stream(items):
    tg = FakeTelegram(); path = tempfile.mktemp(suffix=".db"); tg.admins = {100: "creator"}
    cfg = Config(token="T", db_path=path, api_base=tg.url, warn_ttl=0)
    db = Database(path, 100); bot = ModeratorBot(TelegramAPI("T", tg.url), db, cfg); bot.me_id, bot.username = 999, BOT_NAME
    chat = {"id": -1, "type": "supergroup", "title": "Sim"}
    t0 = time.time()
    for i, (text, _) in enumerate(items[:1000]):
        bot.handle_update({"update_id": i, "message": {"message_id": i + 1, "chat": chat, "date": 0, "text": text,
                           "from": {"id": 1000 + i, "first_name": "U", "username": "u%d" % i}}})
    dt = time.time() - t0
    s = db.stats(-1, 1)
    rules = sum("Правила чата" in t for t in tg.sent())
    out = {"messages": 1000, "seconds": round(dt, 2), "msgs_per_sec": round(1000 / dt),
           "deleted": len(tg.deleted()) - (rules - 1 if rules else 0), "violations_logged": s["total"],
           "by_kind": s["by_kind"], "reminders_sent": rules, "reminders_expected": 10,
           "counter_after": db.get_chat(-1)["msg_counter"]}
    tg.server.shutdown(); tg.server.server_close(); db.conn.close(); os.remove(path)
    return out

def flood():
    m = Moderator(5, 10); n = sum(1 for i in range(20) if m.check(1, 1, f"сообщение {i}", [], now=1000 + i * 0.2))
    return {"sent": 20, "window_s": 10, "flagged": n, "expected": 15}

if __name__ == "__main__":
    items = build()
    print("== 1. Точность на размеченном наборе ==")
    acc = accuracy(items); print(json.dumps(acc, ensure_ascii=False, indent=1))
    print("== 2. Трудные случаи (ожидаемо не ловятся) ==")
    hard = hard_cases()
    for t, k in hard: print(" ", repr(t), "->", k)
    print("== 3. Поток 1000 сообщений через бота ==")
    st = stream(items); print(json.dumps(st, ensure_ascii=False, indent=1))
    print("== 4. Флуд ==")
    fl = flood(); print(fl)
    json.dump({"accuracy": acc, "hard_cases": hard, "stream": st, "flood": fl}, open(os.path.join(os.path.dirname(__file__), "simulation_results.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
