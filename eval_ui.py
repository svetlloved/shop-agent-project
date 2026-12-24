import json
import re
from html import unescape
from http.cookiejar import CookieJar
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, build_opener

from eval import CASES, Turn, normalize

URL = "http://127.0.0.1:8000"


def check_chat():
    browser = build_opener(HTTPCookieProcessor(CookieJar()))
    answers = []
    different_email = Turn(
        "Мой email anna.belova@example.com. Какие у меня заказы?",
        (r"новый чат",),
        r"a-\d+",
    )
    for turn in [*CASES["ask_email"], different_email]:
        data = urlencode({"message": turn.prompt}).encode()
        with browser.open(URL + "/ask", data, timeout=180) as page:
            html = page.read().decode()
        replies = re.findall(
            r"<strong>Поддержка</strong><br>(.*?)</p>", html, re.DOTALL
        )
        answer = unescape(replies[-1])
        answers.append(answer)
        assert all(re.search(pattern, normalize(answer)) for pattern in turn.want), (
            answer
        )
        assert not re.search(turn.avoid, normalize(answer)), answer
    with browser.open(URL + "/new", b"", timeout=10) as page:
        assert "<strong>Поддержка</strong>" not in page.read().decode()
    return answers


if __name__ == "__main__":
    for repeat in range(1, 4):
        print(
            json.dumps(
                {
                    "case": "ask_email_web",
                    "repeat": repeat,
                    "answers": check_chat(),
                    "success": True,
                },
                ensure_ascii=False,
            )
        )
