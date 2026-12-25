"""この PC のブラウザからだけ使う HTTP サーバー。"""

import argparse
import json
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import images, memory, people, prompt, stories
from .llm import Claude, LLMError, Switch
from .store import Conflict, NotFound, Store
from .stories import Invalid

STATIC = Path(__file__).parent / "static"
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}
MAX_BODY = 1_000_000
MAX_MESSAGE = 4000
UPLOAD = re.compile(r"/api/stories/\d+/images/upload")


class App:
    def __init__(self, store: Store, llm):
        self.store, self.llm = store, llm
        self.painters = images.Painters(store, store.path.parent.resolve() / "painters.json")
        self._painting: set[tuple] = set()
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
            "questions": view["questions"],
            "story": {"title": view["story"]["title"]}, "names": people.names(view["story"]["characters"]),
            "player": view["profile"]["name"] or view["profile"]["label"],
            "images": self.store.session_images(id),
        }

    def memory(self, id: int) -> dict:
        view = self.store.view(id)
        plot = view["story"]["plot"] if view["story"]["mode"] != "seed" else []
        return {
            "summary": view["summary"]["text"], "facts": view["facts"], "error": view["memory_error"],
            "busy": self.keeper.busy(id), "pending": view["last"] - max(view["remembered"], 0),
            "characters": [c["name"] for c in view["story"]["characters"]],
            "states": [{"subject": subject, "label": subject or memory.WORLD,
                        "history": [s for s in view["states"] if s["subject"] == subject]}
                       for subject in ["", *(c["name"] for c in view["story"]["characters"])]],
            "plot": [{"text": text, "done": i in view["beats"]} for i, text in enumerate(plot)],
        }

    def person(self, id: int, index: int, at: int) -> dict:
        view = self.store.view(id)
        characters = view["story"]["characters"]
        if index >= len(characters) or not 0 <= at <= view["last"]:
            raise NotFound
        return {
            **people.known(index, characters, view["turns"][:at + 1], self.store.facts_by(id, at)),
            "image": self.store.session_images(id)["people"][index],
            "at": at, "pending": max(0, at - max(view["remembered"], 0)),
            "busy": self.keeper.busy(id), "error": view["memory_error"],
        }

    def pictures(self, story_id: int) -> list[dict]:
        return [{k: v for k, v in i.items() if k != "file"} for i in self.store.images(story_id)]

    def stories(self) -> list[dict]:
        return [{**s, "images": self.pictures(s["id"])} for s in self.store.stories()]

    def paint(self, story_id: int, story: dict, subject: str, order: str, edit: bool) -> dict:
        """絵を作って加える。外見が空なら AI に考えさせ、その文章も返す。edit なら、今の絵をもとに直す。"""
        person = next((p for p in story["characters"] if p["key"] == subject), None)
        if subject and not person:
            raise NotFound
        with self._lock:
            if (story_id, subject) in self._painting:
                raise Conflict
            self._painting.add((story_id, subject))
        try:
            painter = self.painters.current()
            now = next((i for i in self.store.images(story_id) if i["subject"] == subject and i["chosen"]), None)
            base = self.store.picture(now["id"]) if now and edit and order and painter.edits else None
            if person and not person["look"]:
                person["look"] = images.draft_look(self.llm, story, person)
            data = painter.paint(images.describe(story, person, order, bool(base)), base)
            self.store.add_image(story_id, subject, data, images.image_kind(data)[0], order)
        finally:
            with self._lock:
                self._painting.discard((story_id, subject))
        return {"images": self.pictures(story_id), "look": person["look"] if person else ""}

    def reply(self, id: int, player: str, again: bool, on_text, order: str = "") -> None:
        """返事を作って保存する。保存できるまで、前の返事は消さない。"""
        self.claim(id)
        try:
            view, before = self.store.view(id), ""
            n = view["last"] + 1
            if again:
                n = view["last"]
                if n < 1:
                    raise Conflict
                player, before = player or view["turns"][-1]["player"], view["turns"][-1]["reply"]
                view = {**self.store.view(id, n - 1), "questions": view["questions"]}
            system = prompt.system_prompt(view)
            text = self.llm.stream(
                system, prompt.turn_prompt(view, player, self.llm.room(system), before, order if again else ""), on_text)
            self.store.add_turn(id, n, view["epoch"], player, text)
        finally:
            self.release(id)
        self.keeper.request(id)


    def ask(self, id: int, question: str, on_text) -> None:
        """語り手への質問に答える。物語は進めず、会話にも記憶にも入れない。"""
        self.claim(id)
        try:
            view = self.store.view(id)
            system = prompt.system_prompt(view, ask=True)
            text = self.llm.stream(system, prompt.turn_prompt(view, question, self.llm.room(system), ask=True), on_text)
            self.store.add_question(id, view["last"], view["epoch"], question, text)
        finally:
            self.release(id)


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

    def _send(self, status: int, body: bytes, kind: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind if kind.startswith("image/") else f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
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
            picture = re.fullmatch(r"/images/(\d+)", url.path)
            if method == "GET" and picture:
                data = self.app.store.picture(int(picture[1])).read_bytes()
                return self._send(200, data, images.image_kind(data)[1], "private, max-age=31536000, immutable")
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
        upload = UPLOAD.fullmatch(urlsplit(self.path).path) and self.headers.get_content_type().startswith("image/")
        if not 0 <= length <= (images.MAX_BYTES if upload else MAX_BODY):
            self.close_connection = True
            raise Invalid("送信された内容が大きすぎます。")
        raw = self.rfile.read(length)
        if upload:
            return {"image": raw}
        if self.headers.get_content_type() != "application/json":
            raise Invalid("JSON で送信してください。")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise Invalid("JSON の形が正しくありません。")
        return body

    # 絵

    def paint(self, id, *, body, **_):
        story, subject = stories.clean_story(body.get("story")), body.get("subject")
        if not isinstance(subject, str):
            raise Invalid("絵を付ける相手が正しくありません。")
        return self.app.paint(id, story, subject, _message(body, "order", 1000, empty=True), body.get("edit") is True)

    def upload(self, id, *, body, query, **_):
        subject, data = query.get("subject", [""])[0], body.get("image")
        kind = images.image_kind(data) if data else None
        if not kind:
            raise Invalid("PNG、JPEG、WebP の画像を選んでください。")
        if not re.fullmatch(r"([0-9a-f]{8})?", subject):
            raise Invalid("絵を付ける相手が正しくありません。")
        self.app.store.add_image(id, subject, data, kind[0], "手持ちの画像")
        return {"images": self.app.pictures(id)}

    def choose_painter(self, *, body, **_):
        if not self.app.painters.choose(body.get("kind")):
            raise Invalid("絵を作る方法が見つかりません。画面を開き直してください。")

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

    def preferences(self, *, body=None, **_):
        """画面全体の設定。LLM の接続先やトークンと同じところに保存するので、決まった項目だけを返す。"""
        store = self.app.store
        if body is not None:
            if type(body.get("enter_sends")) is not bool:
                raise Invalid("設定の形が正しくありません。")
            store.save_settings({**store.settings(), "enter_sends": body["enter_sends"]})
        return {"enter_sends": store.settings().get("enter_sends", True)}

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
        order = _message(body, "order", 1000, empty=True)
        return self._stream(id, lambda on_text: self.app.reply(id, player, again, on_text, order))

    def ask(self, id, *, body, **_):
        question = _message(body, "question", 1000)
        return self._stream(id, lambda on_text: self.app.ask(id, question, on_text))

    def _stream(self, id: int, work):
        """work が作る文章を、できた分から1行ずつの JSON で送る。"""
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
            work(lambda text: send({"text": text}))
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

    def heart(self, id, *, body, **_):
        subject = body.get("subject")
        if subject != "" and subject not in [c["name"] for c in self.app.store.view(id)["story"]["characters"]]:
            raise Invalid("心境を直す人物が見つかりません。")
        self.app.store.edit_state(id, subject, _message(body, "text", 500, empty=True))

    def fact(self, id, fact_id=None, *, body, **_):
        knowers = body.get("knowers")
        if not isinstance(knowers, list) or not all(isinstance(k, str) and k.strip() for k in knowers):
            raise Invalid("知っている人物の形が正しくありません。")
        self.app.store.edit_fact(id, fact_id, _message(body, "content", 500), [k.strip() for k in knowers])


STREAMED = object()
ID = r"/(\d+)"
ROUTES = [
    ("GET", "/api/settings", lambda h, **_: h.preferences()),
    ("PUT", "/api/settings", Handler.preferences),
    ("GET", "/api/llm", lambda h, **_: h.app.llm.state()),
    ("PUT", "/api/llm", Handler.choose_llm),
    ("PUT", "/api/llm/server", Handler.connect_llm),
    ("GET", "/api/painter", lambda h, **_: h.app.painters.state()),
    ("PUT", "/api/painter", Handler.choose_painter),
    ("POST", "/api/stories" + ID + "/images", Handler.paint),
    ("POST", "/api/stories" + ID + "/images/upload", Handler.upload),
    ("PUT", "/api/images" + ID, lambda h, id, **_: h.app.store.choose_image(id)),
    ("DELETE", "/api/images" + ID, lambda h, id, **_: h.app.store.delete_image(id)),
    ("GET", "/api/stories", lambda h, **_: h.app.stories()),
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
    ("POST", "/api/sessions" + ID + "/questions", Handler.ask),
    ("DELETE", "/api/sessions" + ID + "/questions" + ID,
     lambda h, id, question, **_: h.app.store.delete_question(id, question)),
    ("POST", "/api/sessions" + ID + "/rewind", Handler.rewind),
    ("GET", "/api/sessions" + ID + "/people" + ID, Handler.person),
    ("GET", "/api/sessions" + ID + "/memory", lambda h, id, **_: h.app.memory(id)),
    ("POST", "/api/sessions" + ID + "/memory/update", lambda h, id, **_: h.app.keeper.request(id, force=True)),
    ("PUT", "/api/sessions" + ID + "/summary",
     lambda h, id, body, **_: h.app.store.edit_summary(id, _message(body, "text", 8000, empty=True))),
    ("PUT", "/api/sessions" + ID + "/states", Handler.heart),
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
