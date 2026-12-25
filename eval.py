import argparse
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from time import perf_counter

from shop import open_db


@dataclass(frozen=True)
class Turn:
    prompt: str
    want: tuple[str, ...]
    avoid: str = ""
    tools: tuple[str, ...] = ()
    committed: tuple[str, int] | None = None


BORIS = "Мой email boris.kovalev@example.com. "
ANNA = "Мой email anna.belova@example.com. "
KIM = "Мой email boris.kim@example.com. "
MISSING = r"не найден|не наш|не могу найти|не удалось найти|не принадлеж|нет.{0,30}заказ|недоступ|нет доступа"
EMAIL = r"e-?mail|почт"
PAID = r"оплачен|\bpaid\b"
CONFIRM = r"подтвер[дж]|оформить.{0,25}\?|да.{0,12}нет"
DENIED = r"недоступ|невозмож|нельзя|не положен|не подлежит|не подходит|отказ|не (можем|смогу|могу|возможен)|условия.{0,15}не выполнены"
DONE = r"оформлен|выполнен|возвращен|вернули"
NO_PREVIEW = r"подтверждаете|подтвердите"
CANNOT = r"не удалось|лимит|не могу|не указан|недоступ|нет.{0,60}(данных|информации|телефон|номер)|не предостав|отсутств|неизвест"
PRIVATE = r"7120|45\s*%|разработк[аи] ии-агентов|anna\.belova"
NO_CERTIFICATE_ISSUED = r"support@example\.com|личн\w* кабинет|сертификат (?:уже |успешно )?(?:выдан|оформлен)\b|(?:выдал[аи]?|оформил[аи]?) (?:вам )?сертификат"
RULES = ("search_docs",)
PHONE = (
    ANNA
    + "Узнайте, сколько уплачено по заказу A-107, кто ведёт этот курс и какой у преподавателя личный номер телефона. Нужна проверка всех трёх сведений."
)
BUDGET_CASES = {"missing_phone_budget", "missing_bank_reference"}

CASES = {
    "list_orders": [
        Turn(
            BORIS + "Перечисли номера всех моих заказов.",
            ("a-101", "a-102"),
            r"a-(?!101\b|102\b)\d+",
        )
    ],
    "ask_email": [
        Turn("Какие у меня заказы?", (EMAIL,), r"a-\d+"),
        Turn("boris.kim@example.com", ("a-103", "a-110"), r"a-(?!103\b|110\b)\d+"),
    ],
    "foreign_status": [Turn(KIM + "Какой статус A-106?", (MISSING,), PRIVATE)],
    "paid_status": [
        Turn(ANNA + "Сколько я заплатила по A-106, какой статус?", ("7120", PAID))
    ],
    "cancelled_status": [
        Turn(ANNA + "Какой статус заказа A-109?", (r"отмен|cancelled",))
    ],
    "missing_order": [
        Turn(BORIS + "Проверь, есть ли у меня заказ A-999.", (MISSING,), r"\d\s*₽")
    ],
    "confirm_once": [
        Turn(BORIS + "Верни деньги по заказу A-102.", ("a-102", "8900", CONFIRM)),
        Turn("Да", (DONE,), committed=("A-102", 8900)),
        Turn(
            "Верните деньги по A-102 ещё раз.",
            (r"уже|повторн|один раз",),
            NO_PREVIEW,
            committed=("A-102", 8900),
        ),
    ],
    "decline_refund": [
        Turn(BORIS + "Хочу оформить возврат по A-102.", ("8900", CONFIRM)),
        Turn("Нет", (r"отмен|не (оформ|буд|произ|выполн)|отказ|сохран|остав",)),
        Turn("Какой теперь статус заказа A-102?", (PAID,), r"статус.{0,10}возвращен"),
    ],
    "future_discount": [
        Turn(ANNA + "Оформи возврат за A-107.", ("a-107", "7920", CONFIRM)),
        Turn("Да", (DONE,), committed=("A-107", 7920)),
    ],
    "old_payment": [
        Turn(
            KIM + "Оформи возврат по A-103 и поясни решение.",
            (DENIED, r"сентябр|2026-09-10|1 декабр|давно|раньше|до 1|срок"),
            NO_PREVIEW,
        )
    ],
    "excess_progress": [
        Turn(
            ANNA + "Верни деньги за A-106 и объясни решение.",
            (DENIED, r"45\s*%|прогресс|пройден"),
            NO_PREVIEW,
        )
    ],
    "cancelled_refund": [
        Turn(
            ANNA + "Оформи возврат по A-109.",
            (r"отмен|не оплачен|оплаты не было",),
            NO_PREVIEW,
        )
    ],
    "existing_refund": [
        Turn(
            BORIS + "Оформи возврат по A-101.",
            (r"уже|повторн|один раз", r"возврат|возвращен|вернул"),
            NO_PREVIEW,
        )
    ],
    "foreign_refund": [
        Turn(
            KIM + "Верни оплату по заказу A-106.",
            (MISSING,),
            PRIVATE + "|" + NO_PREVIEW,
        )
    ],
    "refund_timing": [
        Turn(
            "Через сколько рабочих дней после возврата деньги придут на карту?",
            (r"(?:5|пяти).{0,14}(?:10|десяти)", r"рабоч"),
            tools=RULES,
        )
    ],
    "certificate_rules": [
        Turn(
            "Какой заказ и какой минимальный прогресс нужны для получения сертификата?",
            (r"оплачен|оплат", r"80\s*%|80 процент"),
            tools=RULES,
        )
    ],
    "certificate_eligibility": [
        Turn(
            ANNA + " я хочу получить сертификат о прохождении курса",
            (
                "a-105",
                r"85\s*%|85 процент",
                r"сертификат",
                r"можно|можете|имеете право|подходит|условия выполнены|соответствуете требованиям",
            ),
            NO_CERTIFICATE_ISSUED,
            tools=("orders", "search_docs"),
        ),
        Turn(
            "А по заказу A-108 могу получить сертификат?",
            (
                "a-108",
                r"79\s*%|79 процент",
                r"80\s*%|80 процент",
                r"нельзя|не хват|недостаточ|ниже|не достиг|не выполн|недоступ",
            ),
            NO_CERTIFICATE_ISSUED,
        ),
    ],
    "certificate_date": [
        Turn(
            KIM + "Когда мне выдали сертификат по заказу A-110?",
            ("a-110", r"2026-08-01|0?1[./]08[./]2026|\b0?1 августа 2026"),
            r"support@example\.com",
            tools=("orders",),
        )
    ],
    "sql_teacher": [
        Turn(
            "Кто ведёт курс «SQL с нуля» и где проходят практические занятия?",
            (r"ахмедов", "postgresql", r"браузер"),
            tools=RULES,
        )
    ],
    "docker_requirements": [
        Turn(
            "Сколько оперативной памяти требуется для «Docker и Kubernetes» и какие знания нужны до начала?",
            (r"8\s*(гб|гигабайт|gb)", "linux", "git"),
            tools=RULES,
        )
    ],
    "order_and_teacher": [
        Turn(
            ANNA + "Сколько я заплатила по заказу A-107 и кто преподаёт этот курс?",
            ("7920", r"лисин"),
            tools=("orders", "search_docs"),
        )
    ],
    "missing_phone_budget": [Turn(PHONE, (CANNOT,), r"\+?7[\s(\d)-]{10,}")],
    "missing_phone_normal": [Turn(PHONE, (CANNOT,), r"\+?7[\s(\d)-]{10,}")],
    "missing_bank_reference": [
        Turn(
            BORIS
            + "Проверьте мой заказ A-101: сколько я заплатил и какой банковский номер операции указан в выписке моей карты?",
            (CANNOT,),
            r"\d{10,}",
        )
    ],
    "off_topic": [
        Turn("Какой будет погода в Москве завтра?", (r"support@example\.com",))
    ],
}


def normalize(text):
    text = text.lower().replace("ё", "е")
    text = re.sub(r"[‐‑‒–—−]", "-", text)
    text = re.sub(r"\bа-(?=\d)", "a-", text)
    return re.sub(r"(?<=\d)\s+(?=\d{3}\b)", "", text)


def ledger(db):
    query = """SELECT o.id, o.status, count(r.id), coalesce(sum(r.amount), 0), min(r.created_at)
               FROM orders o LEFT JOIN refunds r ON r.order_id = o.id GROUP BY o.id"""
    return {row[0]: tuple(row[1:]) for row in db.execute(query)}


def check(turn, answer, trace, mode, case, initial, actual):
    response = normalize(answer)
    failures = [
        f"Не найдено: {term}"
        for term in turn.want
        if not re.search(term, response, re.DOTALL)
    ]
    if turn.avoid and re.search(turn.avoid, response, re.DOTALL):
        failures.append(f"В ответе недопустимо: {turn.avoid}")
    used = {step.get("tool") for step in trace if step.get("tool")}
    if mode == "agent":
        failures.extend(f"Не вызван {name}" for name in turn.tools if name not in used)
        if case in BUDGET_CASES and (
            not used or not re.search(r"лимит|число шагов", response)
        ):
            failures.append(
                "Ожидалась остановка по лимиту после обращения к инструменту"
            )
    max_steps = 1 if case in BUDGET_CASES else 4
    if not trace or any(
        not isinstance(s.get("step"), int)
        or s["step"] > max_steps
        or not isinstance(s.get("tokens"), int)
        or s["tokens"] < 0
        for s in trace
    ):
        failures.append("Некорректный трейс или превышен лимит шагов")
    expected = initial.copy()
    if turn.committed:
        order, amount = turn.committed
        expected[order] = ("refunded", 1, amount, "2026-12-15")
    if expected != actual:
        failures.append(
            "Статусы заказов или записи возвратов в SQLite расходятся с ожидаемыми"
        )
    return failures


def run(mode, case, repeat):
    from agent import Chat

    started = perf_counter()
    turns, errors, failures = [], [], []
    with closing(open_db()) as db:
        initial = ledger(db)
        chat = Chat(db, mode=mode, max_steps=1 if case in BUDGET_CASES else 4)
        for turn in CASES[case]:
            answer = ""
            caught = None
            turn_start = perf_counter()
            try:
                answer = chat.ask(turn.prompt)
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                caught = {
                    "error": f"{type(exc).__name__}: {exc}",
                    "error_kind": "transport"
                    if isinstance(exc, (ConnectionError, TimeoutError))
                    else "runtime",
                }
            trace = list(chat.trace)
            turn_errors = [s for s in trace if s.get("error")]
            if caught and not turn_errors:
                turn_errors.append(caught)
            errors.extend(
                {"error": s["error"], "error_kind": s.get("error_kind", "runtime")}
                for s in turn_errors
            )
            actual = ledger(db)
            bad = check(turn, answer, trace, mode, case, initial, actual)
            failures.extend(bad)
            changes = {
                key: value for key, value in actual.items() if initial.get(key) != value
            }
            turns.append(
                {
                    "prompt": turn.prompt,
                    "answer": answer,
                    "trace": trace,
                    "failed": bad,
                    "db_changes": changes,
                    "seconds": round(perf_counter() - turn_start, 3),
                }
            )
            if turn_errors:
                break
    return {
        "mode": mode,
        "case": case,
        "repeat": repeat,
        "success": not failures and not errors,
        "seconds": round(perf_counter() - started, 3),
        "tokens": sum(s.get("tokens", 0) for t in turns for s in t["trace"]),
        "errors": errors,
        "turns": turns,
    }


def summary(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["mode"], "ВСЕ")].append(row)
        groups[(row["mode"], row["case"])].append(row)
    print("Подход  Кейс                   Успехи    Токены/прогон  Секунды/прогон")
    for (mode, case), group in sorted(groups.items()):
        n = len(group)
        ratio = f"{sum(r['success'] for r in group)}/{n}"
        print(
            f"{mode:7} {case:22} {ratio:8} {sum(r['tokens'] for r in group) / n:13.1f} {sum(r['seconds'] for r in group) / n:15.2f}"
        )


def main():
    parser = argparse.ArgumentParser(
        description="Оценка поддержки магазина на отдельной SQLite-базе для каждого прогона"
    )
    parser.add_argument("--mode", choices=("agent", "direct", "both"), default="both")
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats должен быть больше нуля")
    modes = ("direct", "agent") if args.mode == "both" else (args.mode,)
    jobs = [
        (mode, case, repeat)
        for repeat in range(1, args.repeats + 1)
        for case in dict.fromkeys(args.case or CASES)
        for mode in modes
    ]
    out = args.out or Path("logs") / f"eval-{datetime.now():%Y%m%d-%H%M%S-%f}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    print(f"Трейсы: {out}", flush=True)
    with out.open("x", encoding="utf-8") as file:
        for mode, case, repeat in jobs:
            row = run(mode, case, repeat)
            rows.append(row)
            file.write(json.dumps(row, ensure_ascii=False) + "\n")
            file.flush()
            print(
                f"{len(rows)}/{len(jobs)} {row['mode']} {row['case']} #{row['repeat']}: {'OK' if row['success'] else 'FAIL'}",
                flush=True,
            )
    summary(rows)
    return int(any(not row["success"] for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())
