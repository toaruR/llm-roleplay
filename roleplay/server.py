"""この PC のブラウザからだけ使う HTTP サーバー。"""

import argparse
import json
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import memory, people, prompt, stories
from .llm import Claude, LLMError, Switch
from .store import Conflict, NotFound, Store
from .stories import Invalid

STATIC = Path(__file__).parent / "static"
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}
MAX_BODY = 1_000_000
MAX_MESSAGE = 4000


class App:
    def __init__(self, store: Store, llm):
        self.store, self.llm = store, llm
        self.keeper = memory.Keeper(store, llm)
        self._writing: set[int] = set()
        self._lock = threading.Lock()

    def claim(self, session_id: int) -> None:
        with self._lock:
            if session_id in self._writing:
                raise Conflict
            self._writing.add(session_id)

    def release(self, session_id: int) -> None:
        with self._lock:
            self._writing.discard(session_id)

    def detail(self, id: int) -> dict:
        view = self.store.view(id)
        return {
            "id": id, "profile_id": view["profile_id"], "title": view["title"], "turns": view["turns"],
            "story": {"title": view["story"]["title"]}, "names": people.names(view["story"]["characters"]),
            "player": view["profile"]["name"] or view["profile"]["label"],
        }

    def memory(self, id: int) -> dict:
        view = self.store.view(id)
        plot = view["story"]["plot"] if view["story"]["mode"] != "seed" else []
        return {
            "summary": view["summary"]["text"], "facts": view["facts"], "error": view["memory_error"],
            "busy": self.keeper.busy(id), "pending": view["last"] - max(view["remembered"], 0),
            "characters": [c["name"] for c in view["story"]["characters"]],
            "plot": [{"text": text, "done": i in view["beats"]} for i, text in enumerate(plot)],
        }

    def person(self, id: int, index: int, at: int) -> dict:
        view = self.store.view(id)
        characters = view["story"]["characters"]
        if index >= len(characters) or not 0 <= at <= view["last"]:
            raise NotFound
        return {
            **people.known(index, characters, view["turns"][:at + 1], self.store.facts_by(id, at)),
            "at": at, "pending": max(0, at - max(view["remembered"], 0)),
            "busy": self.keeper.busy(id), "error": view["memory_error"],
        }

    def reply(self, id: int, player: str, again: bool, on_text) -> None:
        """返事を作って保存する。保存できるまで、前の返事は消さない。"""
        self.claim(id)
        try:
            view = self.store.view(id)
            n = view["last"] + 1
            if again:
                n = view["last"]
                if n < 1:
                    raise Conflict
                player = player or view["turns"][-1]["player"]
                view = self.store.view(id, n - 1)
            system = prompt.system_prompt(view)
            text = self.llm.stream(system, prompt.turn_prompt(view, player, self.llm.room(system)), on_text)
            self.store.add_turn(id, n, view["epoch"], player, text)
        finally:
            self.release(id)
        self.keeper.request(id)


def _message(body: dict, key: str, limit: int = MAX_MESSAGE, empty: bool = False) -> str:
    text = body.get(key) or ""
    if not isinstance(text, str) or len(text) > limit or not (empty or text.strip()):
        raise Invalid(f"1〜{limit} 字で入力してください。")
    return text.strip()


class Handler(BaseHTTPRequestHandler):
    app: App
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass  # 会話の内容につながる情報を端末に残さない

    # 応答

    def _send(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value, status: int = 200) -> None:
        self._send(status, json.dumps(value, ensure_ascii=False).encode(), "application/json")

    # 受付

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def _handle(self, method: str) -> None:
        try:
            body = self._body() if method in ("POST", "PUT") else {}
            # 他のサイトを開いたブラウザから操作されるのを防ぐ
            port = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            origin = self.headers.get("Origin")
            if self.headers.get("Host") not in hosts or (origin and urlsplit(origin).netloc not in hosts):
                return self._json({"error": "この PC の画面からだけ使えます。"}, 403)
            url = urlsplit(self.path)
            if method == "GET" and url.path in FILES:
                name, kind = FILES[url.path]
                return self._send(200, (STATIC / name).read_bytes(), kind)
            for verb, pattern, action in ROUTES:
                match = re.fullmatch(pattern, url.path)
                if verb == method and match:
                    numbers = [int(g) for g in match.groups()]
                    result = action(self, *numbers, body=body, query=parse_qs(url.query))
                    return None if result is STREAMED else self._json(result if result is not None else {})
            raise NotFound
        except Invalid as error:
            self._json({"error": str(error)}, 400)
        except NotFound:
            self._json({"error": "見つかりません。既に削除された可能性があります。"}, 404)
        except Conflict:
            self._json({"error": "他の操作と重なりました。画面を読み込み直してください。"}, 409)
        except LLMError as error:
            self._json({"error": str(error)}, 502)
        except ConnectionError:
            self.close_connection = True

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            raise Invalid("送信された内容が大きすぎます。")
        raw = self.rfile.read(length)
        if self.headers.get_content_type() != "application/json":
            raise Invalid("JSON で送信してください。")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise Invalid("JSON の形が正しくありません。")
        return body

    # LLM の選択

    def choose_llm(self, *, body, **_):
        kind = body.get("kind")
        if kind not in ("claude", "lmstudio"):
            raise Invalid("LLM の種類が正しくありません。")
        self.app.llm.choose(kind, _message(body, "model", 300, empty=True))

    def connect_llm(self, *, body, **_):
        url, token = _message(body, "url", 300), _message(body, "token", 500, empty=True)
        try:
            parts = urlsplit(url if "://" in url else "http://" + url)
            valid = (parts.scheme in ("http", "https") and parts.hostname and parts.port != 0 and "@" not in parts.netloc
                     and parts.path.rstrip("/") in ("", "/v1") and not parts.query and not parts.fragment)
        except ValueError:
            valid = False
        if not valid or not re.fullmatch(r"[!-~]+", url):
            raise Invalid("接続先は http://192.168.0.10:1234 のような形で入力してください。")
        if not re.fullmatch(r"[!-~]*", token):
            raise Invalid("API トークンに使えない文字が入っています。")
        self.app.llm.connect(f"{parts.scheme}://{parts.netloc}", token)
        return self.app.llm.state()

    # 物語とプロファイル

    def draft(self, *, body, **_):
        return stories.draft(self.app.llm, _message(body, "request"))

    def revise(self, *, body, **_):
        number = body.get("number")
        if number is not None and type(number) is not int:
            raise Invalid("直す登場人物が正しくありません。")
        return stories.revise(self.app.llm, body.get("story"), _message(body, "request"), number)

    def turn(self, id, *, body, **_):
        again = body.get("again") is True
        player = _message(body, "player", empty=again)
        self.app.store.view(id)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def send(value) -> None:
            try:
                self.wfile.write(json.dumps(value, ensure_ascii=False).encode() + b"\n")
                self.wfile.flush()
            except OSError:
                pass  # 画面を閉じても、返事は最後まで作って保存する

        try:
            self.app.reply(id, player, again, lambda text: send({"text": text}))
            send({"done": True})
        except LLMError as error:
            send({"error": str(error)})
        except (Conflict, NotFound):
            send({"error": "他の操作と重なりました。画面を読み込み直してください。"})
        except Exception as error:
            send({"error": f"返事を保存できませんでした: {type(error).__name__}"})
            raise
        return STREAMED

    def person(self, id, index, *, query, **_):
        at = query.get("at", [""])[0]
        if not re.fullmatch(r"[0-9]{1,9}", at):
            raise Invalid("ターンの番号が正しくありません。")
        return self.app.person(id, index, int(at))

    def rewind(self, id, *, body, **_):
        to = body.get("to")
        if type(to) is not int:
            raise Invalid("戻り先が正しくありません。")
        self.app.claim(id)
        try:
            self.app.store.rewind(id, to)
        finally:
            self.app.release(id)

    def fact(self, id, fact_id=None, *, body, **_):
        knowers = body.get("knowers")
        if not isinstance(knowers, list) or not all(isinstance(k, str) and k.strip() for k in knowers):
            raise Invalid("知っている人物の形が正しくありません。")
        self.app.store.edit_fact(id, fact_id, _message(body, "content", 500), [k.strip() for k in knowers])


STREAMED = object()
ID = r"/(\d+)"
ROUTES = [
    ("GET", "/api/llm", lambda h, **_: h.app.llm.state()),
    ("PUT", "/api/llm", Handler.choose_llm),
    ("PUT", "/api/llm/server", Handler.connect_llm),
    ("GET", "/api/stories", lambda h, **_: h.app.store.stories()),
    ("POST", "/api/stories", lambda h, body, **_: {"id": h.app.store.save_story(stories.clean_story(body))}),
    ("POST", "/api/stories/draft", Handler.draft),
    ("POST", "/api/stories/revise", Handler.revise),
    ("PUT", "/api/stories" + ID, lambda h, id, body, **_: {"id": h.app.store.save_story(stories.clean_story(body), id)}),
    ("DELETE", "/api/stories" + ID, lambda h, id, **_: h.app.store.delete_story(id)),
    ("GET", "/api/profiles", lambda h, **_: h.app.store.profiles()),
    ("POST", "/api/profiles", lambda h, body, **_: {"id": h.app.store.save_profile(stories.clean_profile(body))}),
    ("PUT", "/api/profiles" + ID,
     lambda h, id, body, **_: {"id": h.app.store.save_profile(stories.clean_profile(body), id)}),
    ("DELETE", "/api/profiles" + ID, lambda h, id, **_: h.app.store.delete_profile(id)),
    ("GET", "/api/profiles" + ID + "/sessions", lambda h, id, **_: h.app.store.sessions(id)),
    ("POST", "/api/profiles" + ID + "/stories" + ID + "/sessions",
     lambda h, profile, story, **_: {"id": h.app.store.start(profile, story)}),
    ("GET", "/api/sessions" + ID, lambda h, id, **_: h.app.detail(id)),
    ("PUT", "/api/sessions" + ID, lambda h, id, body, **_: h.app.store.rename(id, _message(body, "title", 100))),
    ("DELETE", "/api/sessions" + ID, lambda h, id, **_: h.app.store.delete_session(id)),
    ("POST", "/api/sessions" + ID + "/turns", Handler.turn),
    ("POST", "/api/sessions" + ID + "/rewind", Handler.rewind),
    ("GET", "/api/sessions" + ID + "/people" + ID, Handler.person),
    ("GET", "/api/sessions" + ID + "/memory", lambda h, id, **_: h.app.memory(id)),
    ("POST", "/api/sessions" + ID + "/memory/update", lambda h, id, **_: h.app.keeper.request(id, force=True)),
    ("PUT", "/api/sessions" + ID + "/summary",
     lambda h, id, body, **_: h.app.store.edit_summary(id, _message(body, "text", 8000, empty=True))),
    ("POST", "/api/sessions" + ID + "/facts", Handler.fact),
    ("PUT", "/api/sessions" + ID + "/facts" + ID, Handler.fact),
    ("DELETE", "/api/sessions" + ID + "/facts" + ID,
     lambda h, id, fact_id, **_: h.app.store.edit_fact(id, fact_id, None, [])),
]


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # Windows では、同じポートで二重に起動できてしまう
    daemon_threads = True


def make_server(app: App, port: int) -> Server:
    handler = type("BoundHandler", (Handler,), {"app": app})
    return Server(("127.0.0.1", port), handler)


def main() -> None:
    parser = argparse.ArgumentParser(prog="roleplay", description="手元の PC で遊ぶロールプレイ")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--data", type=Path, default=Path(__file__).parent.parent / "data")
    parser.add_argument("--model", help="claude に渡すモデル名(省略時は CLI の既定)")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    store = Store(args.data / "roleplay.sqlite3")
    app = App(store, Switch(store, Claude(args.model)))
    try:
        server = make_server(app, args.port)
    except OSError:
        parser.exit(1, f"ポート {args.port} を使えません。既に起動しているか、--port で別の番号を指定してください。\n")
    url = f"http://127.0.0.1:{args.port}/"
    print(f"{url} で起動しました。Ctrl+C で終了します。", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
