"""スマホから試用版の遊ぶ画面を開くための、合言葉付きの入口。

start.py を動かしたまま、別に起動する。LLM のページ(8798)はスマホには出さない。
通信は暗号化しないので、家の Wi-Fi など、信頼できるネットワークだけで使う。
"""
import argparse
import http.client
import http.server
import secrets
import socket
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
KEY_FILE = HERE / "phone-key.txt"
APP = ("127.0.0.1", 8791)
COOKIE = "trial_key"
MAX_BODY = 40_000_000
LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"  # 見間違えやすい文字を除く

FORM = """<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>合言葉</title>
<style>:root{color-scheme:light dark}body{font:17px/1.8 sans-serif;max-width:24em;margin:3em auto;padding:0 1em}input,button{font:inherit;padding:.4em;width:100%;box-sizing:border-box;margin:.3em 0}</style>
<h1>合言葉</h1><p>NOTE</p><form method="post" action="/key"><input name="key" autocapitalize="off" autocorrect="off" autocomplete="off" autofocus><button>開く</button></form></html>"""


class Door(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60
    key, address = "", ""
    failures: list[float] = []
    lock = threading.Lock()

    def log_message(self, *_):
        pass

    def _page(self, status: int, text: str, headers: dict | None = None, kind: str = "text/html; charset=utf-8"):
        body = text.encode()
        self.close_connection = True
        self.send_response(status)
        for name, value in {"Content-Type": kind, "Content-Length": str(len(body)), "Cache-Control": "no-store", "Connection": "close",
                            "Referrer-Policy": "same-origin", **(headers or {})}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _known(self) -> bool:
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and secrets.compare_digest(value.encode(), self.key.encode()):
                return True
        return False

    def _try(self, given: str):
        """合言葉を確かめる。1分に10回間違えたら、しばらく受け付けない。"""
        with self.lock:
            self.failures[:] = [t for t in self.failures if time.time() - t < 60]
            if len(self.failures) >= 10:
                return self._page(429, FORM.replace("NOTE", "間違いが続いたので止めています。1分待ってください。"))
            if not secrets.compare_digest(given.strip().lower().encode(), self.key.encode()):
                self.failures.append(time.time())
                return self._page(403, FORM.replace("NOTE", "合言葉が違います。"))
        self._page(303, "", {"Location": "/", "Set-Cookie": f"{COOKIE}={self.key}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax"})

    def _handle(self):
        origin = self.headers.get("Origin")
        # 別の名前で呼ばれたり、ほかのサイトから操作されたりするのを防ぐ
        if self.headers.get("Host") != self.address or (origin and origin != f"http://{self.address}"):
            return self._page(403, "この場所からは使えません。", kind="text/plain; charset=utf-8")
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        url = urlsplit(self.path)
        if self.command == "POST" and url.path == "/key":
            if not 0 <= size <= 1000:
                return self._page(400, "形が正しくありません。", kind="text/plain; charset=utf-8")
            return self._try(parse_qs(self.rfile.read(size).decode("utf-8", "replace")).get("key", [""])[0])
        if not self._known():
            return self._page(401, FORM.replace("NOTE", "PC の画面に出ている合言葉を入れてください。"))
        if not 0 <= size <= MAX_BODY or self.headers.get("Transfer-Encoding"):
            return self._page(413, "大きすぎます。", kind="text/plain; charset=utf-8")
        self._pass(self.rfile.read(size) if size else None)

    do_GET = do_POST = do_PUT = do_DELETE = _handle

    def _pass(self, body: bytes | None):
        """試用版の遊ぶ画面へ渡し、返ってきた分から送る。"""
        self.close_connection = True
        connection = http.client.HTTPConnection(*APP, timeout=900)
        try:
            headers = {"Host": f"{APP[0]}:{APP[1]}"}
            if self.headers.get("Content-Type"):
                headers["Content-Type"] = self.headers["Content-Type"]
            try:
                connection.request(self.command, self.path, body, headers)
                response = connection.getresponse()
            except OSError:
                return self._page(502, "試用版が動いていません。PC で start.py を起動してください。", kind="text/plain; charset=utf-8")
            self.send_response(response.status)
            for name in ("Content-Type", "Content-Length", "Cache-Control"):
                if response.getheader(name):
                    self.send_header(name, response.getheader(name))
            self.send_header("Connection", "close")
            self.end_headers()
            while data := response.read1(65536):
                self.wfile.write(data)
                self.wfile.flush()
        except (OSError, http.client.HTTPException):
            pass  # スマホの画面を閉じた。返事は試用版が最後まで作って保存する
        finally:
            connection.close()


def home_address() -> str:
    """家のネットワークでの、この PC の番号。実際には何も送らない。"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]


def main() -> None:
    parser = argparse.ArgumentParser(description="スマホから試用版を開くための入口")
    parser.add_argument("--host", help="待ち受ける番号(省略時は自動)")
    parser.add_argument("--new-key", action="store_true", help="合言葉を作り直す。前に開いたスマホは入れなくなる")
    args = parser.parse_args()
    host, port = args.host or home_address(), 8792
    if args.new_key or not KEY_FILE.exists():
        KEY_FILE.write_text("".join(secrets.choice(LETTERS) for _ in range(12)), encoding="ascii")
    Door.key, Door.address = KEY_FILE.read_text(encoding="ascii").strip(), f"{host}:{port}"
    if len(Door.key) < 12:
        parser.exit(1, "合言葉が短すぎます。--new-key で作り直してください。\n")
    try:
        server = http.server.ThreadingHTTPServer((host, port), Door)
    except OSError as error:
        parser.exit(1, f"{host}:{port} で待ち受けられません: {error}\n")
    server.daemon_threads = True
    print(f"スマホで開く: http://{host}:{port}/\n合言葉: {Door.key}\nCtrl+C で終了します。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
