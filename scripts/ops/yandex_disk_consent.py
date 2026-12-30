#!/usr/bin/env python3
"""Launch a single operator-authorized Yandex Disk verification from a local browser."""

import asyncio
import base64
import hashlib
import os
import re
import secrets
import signal
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from app.integrations.file_workspace.yandex_http import exchange_yandex_code
from scripts.ops.yandex_disk_probe import ProbeError, probe, request

HOST = "localhost:18765"
ORIGIN = f"http://{HOST}"
CALLBACK = "/yandex/callback"
REDIRECT_URI = ORIGIN + CALLBACK
WEB_REDIRECT_URI = "http://localhost/settings/yandex-connections/oauth/callback"
OAUTH_HOST = "oauth.yandex.ru"
SCOPES = "cloud_api:disk.read cloud_api:disk.write"
FORM = """<h1>Проверка записи на Яндекс Диск</h1>
<p>OAuth-доступ разрешает чтение и запись по всему Диску. Эта проверка работает только с папкой
<code>/AI Assistant</code> в корне. Папку создадим, если её ещё нет, и продолжим только при пустой папке.
Проверка использует два разных тестовых содержимых для одного имени и оставит тестовый файл на Диске.</p>
<form method="post" action="/confirm">
<input type="hidden" name="confirmation" value="{nonce}">
<button type="submit">Разрешить запись и запустить проверку</button>
</form>"""


class ConsentTimeout(BaseException):
    """Escape the HTTP server's request-level exception handler."""


def deadline(_signal, _frame):
    raise ConsentTimeout


def check_registration(client_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", client_id):
        raise ProbeError("Некорректный идентификатор приложения Яндекса.")
    status, info = request(OAUTH_HOST, "GET", f"/client/{client_id}/info", metadata=True)
    callbacks = info.get("callback") if status == 200 and info.get("id") == client_id else None
    registered = callbacks.split() if isinstance(callbacks, str) else []
    if REDIRECT_URI not in registered and registered != [WEB_REDIRECT_URI]:
        raise ProbeError(f"Яндекс не подтвердил регистрацию {REDIRECT_URI}. Браузер не открыт.")
    scopes = info.get("scope")
    if not isinstance(scopes, list) or not all(scope in scopes for scope in SCOPES.split()):
        raise ProbeError("Для приложения не зарегистрированы права чтения и записи Диска.")
    return REDIRECT_URI in registered


def authorization_url(client_id, state, verifier):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "force_confirm": "yes",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"https://{OAUTH_HOST}/authorize?{urlencode(params)}"


class ConsentServer(HTTPServer):
    timeout = 1

    def __init__(self, client_id, client_secret):
        self.client_id = client_id
        self.client_secret = client_secret
        self.state = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(48)
        self.browser = secrets.token_urlsafe(32)
        self.confirmation = secrets.token_urlsafe(32)
        self.code = None
        self.result = None
        super().__init__(("127.0.0.1", 18765), ConsentHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(3)
        return connection, address

    def handle_error(self, _request, _address):
        pass  # Never emit callback URLs, request data or provider exceptions.


class ConsentHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler may include an untrusted request line in errors.
        self.page(code, "Запрос отклонён.")

    def page(self, status, content, **headers):
        body = f'<!doctype html><html lang="ru"><meta charset="utf-8"><title>Проверка Диска</title>{content}</html>'
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin" if self.path == "/confirm" else "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; form-action 'self'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def same_browser(self):
        cookies = [
            cookie.strip()
            for header in self.headers.get_all("Cookie", [])
            for cookie in header.split(";")
            if cookie.strip().startswith("p23_browser=")
        ]
        return cookies == [f"p23_browser={self.server.browser}"]

    def do_GET(self):
        if self.headers.get_all("Host") != [HOST] or len(self.path) > 4096:
            self.send_error(400)
            return
        if self.path == "/confirm" and self.server.code and self.same_browser():
            self.page(200, FORM.format(nonce=self.server.confirmation))
            return
        url = urlsplit(self.path)
        if url.scheme or url.netloc or url.path != CALLBACK or self.server.state is None:
            self.send_error(404)
            return
        try:
            params = parse_qs(url.query, max_num_fields=8, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            self.send_error(400)
            return
        states = params.get("state", [])
        if len(states) != 1 or not secrets.compare_digest(states[0].encode("utf-8"), self.server.state.encode("ascii")):
            self.send_error(400)
            return
        self.server.state = None
        codes = params.get("code", [])
        if "error" in params or len(codes) != 1 or not re.fullmatch(r"[!-~]{1,2048}", codes[0]):
            self.server.result = 1
            self.send_error(400)
            return
        self.server.code = codes[0]
        self.page(
            303,
            "Откройте страницу подтверждения.",
            Location="/confirm",
            **{"Set-Cookie": f"p23_browser={self.server.browser}; HttpOnly; SameSite=Lax; Path=/confirm"},
        )

    def do_POST(self):
        length = self.headers.get_all("Content-Length")
        if (
            self.path != "/confirm"
            or self.headers.get_all("Host") != [HOST]
            or self.headers.get_all("Origin") != [ORIGIN]
            or self.headers.get_all("Content-Type") != ["application/x-www-form-urlencoded"]
            or self.headers.get_all("Transfer-Encoding") is not None
            or not self.same_browser()
            or self.server.code is None
            or not length
            or len(length) != 1
            or not re.fullmatch(r"[0-9]{1,3}", length[0])
        ):
            self.send_error(400)
            return
        received = self.rfile.read(int(length[0]))
        expected = f"confirmation={self.server.confirmation}".encode("ascii")
        if not secrets.compare_digest(received, expected):
            self.send_error(400)
            return

        code, verifier = self.server.code, self.server.verifier
        self.server.code = self.server.verifier = None
        self.server.result = 1
        try:
            response = asyncio.run(
                exchange_yandex_code(
                    code=code,
                    verifier=verifier,
                    client_id=self.server.client_id,
                    client_secret=self.server.client_secret,
                )
            )
            # Yandex omits scope when it grants the complete requested set.
            scope = response.get("scope", SCOPES)
            token = response.get("access_token")
            if (
                not isinstance(scope, str)
                or sorted(scope.split()) != sorted(SCOPES.split())
                or not isinstance(token, str)
                or not re.fullmatch(r"[A-Za-z0-9._~-]{1,2048}", token)
            ):
                raise ProbeError("Яндекс не подтвердил ожидаемые права и токен.")
            probe(token)
        except ProbeError as exc:
            # ProbeError messages are fixed operator-safe text from the probe.
            print(f"Результат не подтверждён. {exc}", file=sys.stderr)
            self.page(200, "Результат не подтверждён. Подробности в терминале.")
            return
        except Exception:
            print("Проверка прервана. Проверьте тестовую папку вручную.", file=sys.stderr)
            self.page(200, "Проверка прервана. Подробности в терминале.")
            return
        self.server.result = 0
        self.page(200, "Получен HTTP 409. Файл конкурента сохранён, дополнительных файлов нет.")


def main():
    if len(sys.argv) != 1 or not sys.stdin.isatty() or "SSLKEYLOGFILE" in os.environ:
        print("Запустите скрипт в терминале без аргументов и без SSLKEYLOGFILE.", file=sys.stderr)
        return 2
    handler = signal.signal(signal.SIGALRM, deadline)
    try:
        signal.setitimer(signal.ITIMER_REAL, 15)
        from app.core.config import settings

        client_id = settings.YANDEX_DISK_CLIENT_ID
        client_secret = settings.YANDEX_DISK_CLIENT_SECRET.get_secret_value()
        if not client_secret:
            raise ProbeError("Секрет приложения Яндекса отсутствует.")
        callback_listed = check_registration(client_id)
        signal.setitimer(signal.ITIMER_REAL, 300)
        if not callback_listed:
            print(
                "Яндекс показывает только основной адрес. Проверьте регистрацию отдельного адреса "
                "в настройках OAuth-приложения.",
                file=sys.stderr,
            )
            if input(f"Введите зарегистрированный адрес {REDIRECT_URI} целиком: ") != REDIRECT_URI:
                raise ProbeError("Регистрация отдельного адреса не подтверждена. Браузер не открыт.")
        with ConsentServer(client_id, client_secret) as server:
            signal.setitimer(signal.ITIMER_REAL, 300)
            if not webbrowser.open(authorization_url(client_id, server.state, server.verifier)):
                raise ProbeError("Не удалось открыть браузер.")
            while server.result is None:
                server.handle_request()
            if server.result == 0:
                print("Получен HTTP 409. Файл конкурента сохранён, дополнительных файлов нет.")
            else:
                print("Запуск не подтвердил сохранение файла конкурента.", file=sys.stderr)
            return server.result
    except ConsentTimeout:
        print("Время запуска истекло. Если запись началась, проверьте тестовую папку вручную.", file=sys.stderr)
    except ProbeError as exc:
        print(exc, file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print("Запуск остановлен. Результат проверки не подтверждён.", file=sys.stderr)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, handler)
    return 1


if __name__ == "__main__":
    sys.exit(main())
