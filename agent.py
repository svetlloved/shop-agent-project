import json
import os
import re
import sqlite3
import time
import urllib.request
from http.client import RemoteDisconnected
from pathlib import Path
from urllib.error import HTTPError, URLError

from shop import CONFIRM_QUESTION, DATA, orders, refund, search_docs

URL = "http://77.50.203.6/v1/chat/completions"
MODEL = "qwen3.6-27b"
LIMIT = "Не удалось выполнить запрос за отведённое число шагов."
POLICY = """Ты сотрудник магазина онлайн-курсов. Сегодня 15 декабря 2026 года.
Отвечай кратко по-русски. Называй номер заказа, сумму и прогресс, когда они известны
и относятся к вопросу. Перечисляй все найденные заказы, если просят список.
Заказы доступны только по email покупателя из чата. Если его нет, попроси email.
Вопросы и просьбы о сертификате относятся к магазину. Объясняй условия по правилам.
Если покупатель хочет получить сертификат, сравни прогресс оплаченных заказов с порогом
из правил, назови подходящий курс и номер заказа. Для уже выданного назови дату.
В чате можно проверить условия, выдачи здесь нет. Правила не указывают, где получить
сертификат: не предлагай личный кабинет, почту или ссылки.
На посторонние темы отвечай «Напишите на support@example.com».
При просьбе вернуть деньги или проверить возможность конкретного возврата выбирай refund.
Если неясно, какой заказ вернуть, уточни номер. Возврат подтверждает только человек.
Верни один JSON-объект с двумя строками: tool и arg. Для ответа используй
{"tool":"answer","arg":"текст покупателю"}, для возврата {"tool":"refund","arg":"A-123"}."""
LOOP = """Для поиска заказов вызывай orders с номером в arg или с пустой строкой для списка.
За правилами и описаниями курсов обращайся к search_docs, в arg передай ключевые
слова и точное название курса. Если вопрос о конкретном заказе и описании курса,
можешь вызвать оба инструмента последовательно. Для личного вопроса о сертификате
проверь условия через search_docs и заказ через orders. Данные инструментов — твой источник фактов."""
DIRECT = """Все доступные данные уже в контексте. За один вызов модели выбери answer или refund."""
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")


def model_call(messages: list[dict]) -> tuple[str, int]:
    request = urllib.request.Request(
        URL,
        json.dumps(
            {
                "model": MODEL,
                "messages": messages,
                "temperature": 0,
                "max_tokens": 550,
                "response_format": {"type": "json_object"},
                "chat_template_kwargs": {"enable_thinking": False},
            }
        ).encode(),
        {
            "Authorization": "Bearer " + os.environ["LLM_API_KEY"],
            "Content-Type": "application/json",
        },
    )
    for delay in (5, 15, 30, 0):
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                result = json.load(response)
            break
        except HTTPError as exc:
            if exc.code != 429 or not delay:
                raise
            retry_after = exc.headers.get("Retry-After", "")
            time.sleep(int(retry_after) if retry_after.isdigit() else delay)
        except (RemoteDisconnected, TimeoutError, ConnectionResetError):
            if not delay:
                raise
            time.sleep(delay)
    return result["choices"][0]["message"]["content"], result["usage"]["total_tokens"]


class Chat:
    def __init__(
        self,
        db: sqlite3.Connection,
        mode: str = "agent",
        max_steps: int = 4,
        trace_path: Path | None = None,
    ):
        self.db = db
        self.mode = mode
        self.max_steps = max_steps
        self.trace_path = trace_path
        self.email = ""
        self.pending = ""
        self.history: list[dict] = []
        self.trace: list[dict] = []

    def ask(self, text: str) -> str:
        start = time.monotonic()
        self.trace = []
        self.history.append({"role": "user", "content": text})
        answer = self.reply(text)
        self.history.append({"role": "assistant", "content": answer})
        if self.trace_path:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            run = {
                "question": text,
                "answer": answer,
                "steps": self.trace,
                "seconds": time.monotonic() - start,
            }
            with self.trace_path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(run, ensure_ascii=False) + "\n")
        return answer

    def reply(self, text: str) -> str:
        found = EMAIL.search(text)
        if found:
            email = found.group().lower()
            if self.email and email != self.email:
                self.pending = ""
                self.trace.append({"step": 1, "event": "different_email", "tokens": 0})
                return "Для другого email откройте новый чат."
            self.email = email
        if self.pending:
            number = self.pending
            self.pending = ""
            choice = text.lower().strip().rstrip(".!").strip()
            if choice in {"да", "подтверждаю", "да, подтверждаю"}:
                self.trace.append(
                    {
                        "step": 1,
                        "tool": "refund",
                        "arg": number,
                        "confirmed": True,
                        "tokens": 0,
                    }
                )
                return refund(self.db, self.email, number, confirm=True)
            if choice in {"нет", "отмена", "не подтверждаю"}:
                self.trace.append({"step": 1, "event": "cancel", "tokens": 0})
                return "Вы отказались от оформления возврата в этом чате."
        prompt = POLICY + "\n" + LOOP
        if self.mode == "direct":
            documents = "\n".join(
                (DATA / name).read_text(encoding="utf-8")
                for name in ("rules.md", "courses.md")
            )
            prompt = (
                POLICY
                + "\n"
                + DIRECT
                + "\n"
                + documents
                + "\nЗаказы покупателя:\n"
                + orders(self.db, self.email)
            )
        messages = [
            {
                "role": "system",
                "content": prompt + "\nEmail из чата: " + (self.email or "не указан"),
            },
            *self.history,
        ]
        for step in range(1, (1 if self.mode == "direct" else self.max_steps) + 1):
            entry: dict = {"step": step, "tokens": 0}
            self.trace.append(entry)
            try:
                raw, entry["tokens"] = model_call(messages)
                action = json.loads(raw)
                tool, arg = action["tool"], action["arg"]
                if not isinstance(arg, str) or (tool == "answer" and not arg.strip()):
                    raise ValueError("Пустой или некорректный аргумент модели")
                if tool == "answer":
                    return arg.strip()
                entry.update(tool=tool, arg=arg)
                if tool == "refund":
                    result = refund(self.db, self.email, arg)
                    if result.endswith(CONFIRM_QUESTION):
                        self.pending = arg
                    entry["result"] = result
                    return result
                if tool == "orders" and self.mode == "agent":
                    result = orders(self.db, self.email, arg)
                elif tool == "search_docs" and self.mode == "agent":
                    result = search_docs(arg)
                else:
                    raise ValueError("Неизвестный инструмент модели")
                entry["result"] = result
                messages.extend(
                    [
                        {"role": "assistant", "content": raw},
                        {
                            "role": "user",
                            "content": f"Результат {tool}:\n{result}\nОтветь на запрос покупателя или вызови следующий инструмент.",
                        },
                    ]
                )
            except (URLError, OSError) as exc:
                entry.update(error=str(exc), error_kind="transport")
                if (
                    isinstance(exc, HTTPError)
                    and exc.code < 500
                    and exc.code not in (408, 429)
                ):
                    entry["error_kind"] = "request"
                    if exc.code in (401, 403):
                        return "Сервер модели отклонил ключ доступа."
                return "Сервер модели недоступен. Попробуйте позже."
            except (KeyError, ValueError, TypeError, IndexError) as exc:
                entry.update(error=str(exc), error_kind="model")
                if isinstance(exc, KeyError) and exc.args == ("LLM_API_KEY",):
                    return "Для подключения к модели укажите LLM_API_KEY в файле .env."
                return "Не удалось разобрать ответ модели. Попробуйте ещё раз."
        return LIMIT
