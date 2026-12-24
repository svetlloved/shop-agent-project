import os
import secrets
from html import escape
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from sqlite3 import Connection
from typing import ClassVar
from urllib.parse import parse_qs

from agent import Chat
from shop import open_db

ROOT = Path(__file__).resolve().parent
History = list[tuple[str, str]]
Session = tuple[Chat, History]


def page(history: History) -> bytes:
    rows = "".join(
        f"<p><strong>{role}</strong><br>{escape(message)}</p>"
        for role, message in history
    )
    return f"""<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Поддержка магазина курсов</title>
<style>
body {{font: 17px/1.5 system-ui,sans-serif; max-width: 42rem; margin: 3rem auto; padding: 0 1rem}}
p {{white-space: pre-wrap; overflow-wrap: anywhere}}
textarea {{width: 100%; box-sizing: border-box; padding: .6rem; font: inherit}}
button {{padding: .4rem .8rem; font: inherit; cursor: pointer}}
</style>
<main><h1>Поддержка магазина курсов</h1>
<form action="/new" method="post"><button>Новый чат</button></form>
{rows}
<form action="/ask" method="post">
<label for="message">Ваше сообщение</label>
<textarea id="message" name="message" rows="3" maxlength="4000" required autofocus></textarea>
<button>Отправить</button></form></main></html>""".encode()


class Handler(BaseHTTPRequestHandler):
    db: ClassVar[Connection]
    sessions: ClassVar[dict[str, Session]] = {}

    def session(self) -> tuple[str, Session]:
        cookies: SimpleCookie = SimpleCookie(self.headers.get("Cookie", ""))
        cookie = cookies.get("session")
        key = cookie.value if cookie else ""
        if key not in self.sessions:
            key = secrets.token_urlsafe(24)
            self.sessions[key] = self.new_chat()
        return key, self.sessions[key]

    def new_chat(self) -> Session:
        return Chat(self.db, trace_path=ROOT / "logs" / "chat.jsonl"), []

    def send_page(self, status: HTTPStatus, key: str, body: bytes = b"") -> None:
        self.send_response(status)
        if status == HTTPStatus.SEE_OTHER:
            self.send_header("Location", "/")
        self.send_header(
            "Set-Cookie", f"session={key}; Path=/; HttpOnly; SameSite=Strict"
        )
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path != "/":
            self.send_error(404)
            return
        key, (_, history) = self.session()
        self.send_page(HTTPStatus.OK, key, page(history))

    def do_POST(self) -> None:
        if self.path not in ("/new", "/ask"):
            self.send_error(404)
            return
        key, (chat, history) = self.session()
        if self.path == "/new":
            self.sessions[key] = self.new_chat()
        else:
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 <= size <= 64000:
                    raise ValueError
                fields = parse_qs(self.rfile.read(size).decode("utf-8"))
            except ValueError:
                self.send_error(400)
                return
            message = fields.get("message", [""])[0].strip()
            if 0 < len(message) <= 4000:
                history.extend([("Вы", message), ("Поддержка", chat.ask(message))])
        self.send_page(HTTPStatus.SEE_OTHER, key)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    with HTTPServer(("127.0.0.1", port), Handler) as server:
        Handler.db = open_db(ROOT / "shop.db")
        print(f"Чат поддержки: http://127.0.0.1:{port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            Handler.db.close()
