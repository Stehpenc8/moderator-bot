"""Поддельный сервер Telegram Bot API для тестов (работает на localhost)."""
import json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BOT_ID, BOT_NAME = 999, "test_mod_bot"


class FakeTelegram:
    def __init__(self):
        self.calls = []                 # (method, params)
        self.updates = []               # очередь для getUpdates
        self.admins = {100: "creator"}  # user_id -> статус
        self.bot_can_delete = True
        self.blocked_dm = set()          # пользователи, не нажавшие Start у бота
        self.next_id = 1000
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                method = self.path.rsplit("/", 1)[-1]
                with outer.lock:
                    outer.calls.append((method, body))
                    resp = outer.handle(method, body)
                data = json.dumps(resp).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True).start()

    def handle(self, method, p):
        ok = lambda r: {"ok": True, "result": r}
        if method == "getMe":
            return ok({"id": BOT_ID, "is_bot": True, "username": BOT_NAME})
        if method == "getUpdates":
            ups, self.updates = self.updates, []
            return ok(ups)
        if method == "sendMessage":
            if p["chat_id"] in self.blocked_dm:
                return {"ok": False, "error_code": 403, "description": "Forbidden: bot can't initiate conversation with a user"}
            self.next_id += 1
            return ok({"message_id": self.next_id, "chat": {"id": p["chat_id"]}, "text": p["text"]})
        if method in ("setMyCommands", "answerCallbackQuery", "editMessageText"):
            return ok(True)
        if method == "deleteMessage":
            if not self.bot_can_delete:
                return {"ok": False, "error_code": 400, "description": "Bad Request: not enough rights to delete a message"}
            return ok(True)
        if method == "getChatAdministrators":
            return ok([{"status": s, "user": {"id": uid}} for uid, s in self.admins.items()])
        if method == "getChatMember":
            if p["user_id"] == BOT_ID:
                return ok({"status": "administrator", "can_delete_messages": self.bot_can_delete, "user": {"id": BOT_ID}})
            return ok({"status": self.admins.get(p["user_id"], "member"), "user": {"id": p["user_id"]}})
        return {"ok": False, "error_code": 404, "description": "unknown method"}

    def sent(self):    return [p["text"] for m, p in self.calls if m == "sendMessage"]
    def sent_to(self, chat_id): return [p["text"] for m, p in self.calls if m == "sendMessage" and p["chat_id"] == chat_id]
    def called(self, method): return [p for m, p in self.calls if m == method]
    def deleted(self): return [p["message_id"] for m, p in self.calls if m == "deleteMessage"]
    def reset(self):   self.calls.clear()
