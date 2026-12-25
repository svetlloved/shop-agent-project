import re
import sqlite3
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"
TODAY = "2026-12-15"
PAYMENT_CUTOFF = "2026-12-01"
CONFIRM_QUESTION = "Подтверждаете возврат?"
ASK_EMAIL = "Укажите email, на который оформлен заказ."
MISSING_ORDER = "Заказ с таким номером для вашего email не найден."
STATUS = {"paid": "оплачен", "refunded": "возвращён", "cancelled": "отменён"}


def open_db(path: str | Path = ":memory:") -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        ready = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='orders'"
        )
        if ready.fetchone() is None:
            db.executescript((DATA / "shop.sql").read_text(encoding="utf-8"))
        db.execute("PRAGMA foreign_keys = ON")
        return db
    except sqlite3.Error:
        db.close()
        raise


def _order_rows(db: sqlite3.Connection, email: str, order_id: str) -> sqlite3.Cursor:
    query = """
        SELECT o.id, o.status, o.amount, o.progress_pct, o.created_at, c.title, c.start_date,
               r.created_at AS refunded_at, r.amount AS refunded_amount, cert.created_at AS certified_at
        FROM orders o
        JOIN customers u ON u.id = o.customer_id
        JOIN courses c ON c.id = o.course_id
        LEFT JOIN refunds r ON r.order_id = o.id
        LEFT JOIN certificates cert ON cert.order_id = o.id
        WHERE u.email = ? COLLATE NOCASE
    """
    params = [email.strip()]
    if order_id:
        query += " AND o.id = ?"
        params.append(order_id.strip().upper())
    return db.execute(query + " ORDER BY o.id", params)


def orders(db: sqlite3.Connection, email: str, order_id: str = "") -> str:
    if not email or not email.strip():
        return ASK_EMAIL
    lines = []
    for row in _order_rows(db, email, order_id):
        paid = 0 if row["status"] == "cancelled" else row["amount"]
        line = (
            f"{row['id']} — «{row['title']}», {STATUS[row['status']]}. "
            f"Оплачено {paid} ₽. Пройдено {row['progress_pct']}%. Дата заказа {row['created_at']}."
        )
        if row["certified_at"]:
            line += f" Сертификат выдан {row['certified_at']}."
        lines.append(line)
    if not lines:
        return MISSING_ORDER if order_id else "Для вашего email заказов не найдено."
    return "\n".join(lines)


def refund(
    db: sqlite3.Connection, email: str, order_id: str, confirm: bool = False
) -> str:
    if not email or not email.strip():
        return ASK_EMAIL
    if not order_id or not order_id.strip():
        return "Укажите номер заказа для возврата."
    with db:
        if confirm is True:
            db.execute("BEGIN IMMEDIATE")
        row = _order_rows(db, email, order_id).fetchone()
        if row is None:
            return MISSING_ORDER
        number = row["id"]
        if row["refunded_at"]:
            return f"Возврат по заказу {number} уже оформлен {row['refunded_at']} на {row['refunded_amount']} ₽."
        if row["status"] == "refunded":
            return f"Возврат по заказу {number} уже оформлен."
        if row["status"] == "cancelled":
            return f"Заказ {number} отменён, оплаты не было."
        if row["start_date"] <= TODAY:
            restrictions = []
            if row["created_at"] < PAYMENT_CUTOFF:
                restrictions.append(
                    f"заказ оплачен {row['created_at']}, раньше 1 декабря 2026"
                )
            if row["progress_pct"] >= 30:
                restrictions.append(
                    f"пройдено {row['progress_pct']}% при условии возврата меньше 30%"
                )
            if restrictions:
                return (
                    f"Возврат по заказу {number} недоступен. Курс уже начался, "
                    + " и ".join(restrictions)
                    + "."
                )
        amount = row["amount"]
        if confirm is not True:
            return f"Можно вернуть {amount} ₽ по заказу {number} («{row['title']}»). {CONFIRM_QUESTION}"
        db.execute(
            "INSERT INTO refunds(order_id, amount, created_at, reason) VALUES (?, ?, ?, ?)",
            (number, amount, TODAY, "По запросу покупателя"),
        )
        db.execute("UPDATE orders SET status = 'refunded' WHERE id = ?", (number,))
        return f"Возврат по заказу {number} оформлен. {amount} ₽ поступят на карту за 5–10 рабочих дней."


def _terms(text: str) -> set[str]:
    words = re.findall(r"[а-яa-z0-9]+", text.lower().replace("ё", "е"))
    return {
        word[:5] if re.fullmatch(r"[а-я]+", word) else word
        for word in words
        if len(word) > 1
    }


def search_docs(query: str) -> str:
    terms = _terms(query)
    sections = []
    for filename in ("rules.md", "courses.md"):
        source = (DATA / filename).read_text(encoding="utf-8")
        for part in re.split(r"^#{1,2} ", source, flags=re.MULTILINE)[1:]:
            heading, _, body = part.strip().partition("\n")
            sections.append(
                (filename, heading, body.strip(), _terms(heading), _terms(body))
            )
    scores = []
    for filename, heading, body, title_terms, body_terms in sections:
        score = 0
        for term in terms & (title_terms | body_terms):
            frequency = sum(
                term in titles or term in bodies for _, _, _, titles, bodies in sections
            )
            score += (4 if term in title_terms else 1) / frequency
        if score:
            scores.append((score, f"[{filename} — {heading}]\n{body}"))
    scores.sort(key=lambda result: result[0], reverse=True)
    return (
        "\n\n".join(passage for _, passage in scores[:3])
        or "В справочнике совпадений не найдено."
    )
