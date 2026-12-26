"""ブラウザの中の LLM で遊ぶ試用版。

LM Studio と同じ形の窓口を開き、届いた仕事をブラウザのタブ(index.html)に渡す。
遊んでいるデータ(data/)は変えず、初めに写しを作って使う。写しを作り直すときは --fresh を付ける。
"""
import argparse
import http.server
import json
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
from roleplay.store import Store  # noqa: E402

MODEL = "browser"
FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/index.min.js": ("wllama/index.min.js", "text/javascript"),
         "/wllama.wasm": ("wllama/wasm/wllama.wasm", "application/wasm")}


class Bridge:
    """アプリからの仕事を1つずつブラウザに渡し、書けた分から返す。"""

    def __init__(self):
        self.jobs = queue.Queue()
        self.results: dict[str, queue.Queue] = {}
        self.name, self.context, self.seen = "", 0, 0.0

    def ready(self) -> bool:
        return bool(self.context) and time.time() - self.seen < 45


bridge = Bridge()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    port = 0

    def log_message(self, *_):
        pass

    def _send(self, status: int, body: bytes, kind: str = "application/json"):
        self.send_response(status)
        for key, value in {"Content-Type": kind, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                           # wllama が複数のスレッドを使うのに要る
                           "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Embedder-Policy": "require-corp"}.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value):
        self._send(status, json.dumps(value, ensure_ascii=False).encode())

    def _refused(self) -> bool:
        """ほかのサイトのページから使われないようにする。"""
        here = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        origin = self.headers.get("Origin")
        if self.headers.get("Host") in here and (origin is None or origin.removeprefix("http://") in here):
            return False
        self.close_connection = True
        self._json(403, {"error": {"message": "この場所からは使えません。"}})
        return True

    def do_GET(self):
        if self._refused():
            return
        path = self.path.split("?")[0]
        if path in FILES:
            name, kind = FILES[path]
            return self._send(200, (HERE / name).read_bytes(), kind)
        if path == "/api/v1/models":
            loaded = [{"id": MODEL, "config": {"context_length": bridge.context}}] if bridge.ready() else []
            name = bridge.name if loaded else "ブラウザの LLM(未読み込み)"
            return self._json(200, {"models": [{"type": "llm", "key": MODEL, "display_name": name, "loaded_instances": loaded}]})
        self._json(404, {"error": {"message": "ありません。"}})

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(size)
        if self._refused():
            return
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self._json(400, {"error": {"message": "形が正しくありません。"}})
        if self.path == "/v1/chat/completions":
            return self._chat(body)
        if self.path == "/next":  # ブラウザのタブが、次の仕事を待つ
            bridge.name, bridge.context, bridge.seen = str(body["name"]), int(body["context"]), time.time()
            until = time.time() + 20
            while (left := until - time.time()) > 0:
                try:
                    job = bridge.jobs.get(timeout=left)
                except queue.Empty:
                    break
                if job["id"] in bridge.results:  # 待つのをやめた仕事は渡さない
                    return self._json(200, job)
            return self._json(200, {})
        if self.path == "/part":
            bridge.seen = time.time()
            box = bridge.results.get(body.get("id"))
            if box:
                box.put(body)
            return self._json(200, {"go": bool(box)})
        self._json(404, {"error": {"message": "ありません。"}})

    def _chat(self, body: dict):
        if not bridge.ready():
            return self._json(503, {"error": {"message": f"ブラウザの LLM が読み込まれていません。http://127.0.0.1:{self.port}/ を開いて「読み込む」を押してください。"}})
        id, box = uuid.uuid4().hex, queue.Queue()
        bridge.results[id] = box
        bridge.jobs.put({"id": id, "messages": body["messages"], "response_format": body.get("response_format")})
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            while True:
                try:
                    part = box.get(timeout=5)
                except queue.Empty:
                    if not bridge.ready():
                        return self._event({"error": {"message": "ブラウザの LLM のタブが閉じられたか、応答しなくなりました。"}})
                    self._write(": wait\n\n")  # 相手が待つのをやめたら、ここで分かる
                    continue
                if part.get("error"):
                    return self._event({"error": {"message": str(part["error"])[:300]}})
                self._event({"choices": [{"delta": {"content": part.get("text", "")}, "finish_reason": part.get("finish")}]})
                if part.get("finish"):
                    return
        except OSError:
            pass
        finally:
            bridge.results.pop(id, None)

    def _event(self, value: dict):
        self._write(f"data: {json.dumps(value, ensure_ascii=False)}\n\n")

    def _write(self, text: str):
        self.wfile.write(text.encode())
        self.wfile.flush()


def copy_data(folder: Path, port: int) -> None:
    if not (folder / "roleplay.sqlite3").exists():
        folder.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(f"{(ROOT / 'data/roleplay.sqlite3').as_uri()}?mode=ro", uri=True)
        target = sqlite3.connect(folder / "roleplay.sqlite3")
        source.backup(target)
        source.close()
        target.close()
        if (ROOT / "data/images").exists():
            shutil.copytree(ROOT / "data/images", folder / "images", dirs_exist_ok=True)
    # 接続先の設定も写しだけを変える。前の接続先とトークンは写しに残さない
    Store(folder / "roleplay.sqlite3").save_settings({"kind": "lmstudio", "url": f"http://127.0.0.1:{port}", "token": "", "model": MODEL})


def main() -> None:
    parser = argparse.ArgumentParser(description="ブラウザの中の LLM で遊ぶ試用版")
    parser.add_argument("--fresh", action="store_true", help="写しを捨てて、今のデータから作り直す")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    port, app_port, folder = 8798, 8791, HERE / "data"
    Handler.port = port
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        parser.exit(1, f"ポート {port} を使えません。既に起動していないか確かめてください。\n")
    if args.fresh and folder.exists():
        shutil.rmtree(folder)
    copy_data(folder, port)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    app = subprocess.Popen([sys.executable, "-m", "roleplay", "--port", str(app_port), "--data", str(folder), "--no-browser"], cwd=ROOT)
    print(f"LLM: http://127.0.0.1:{port}/  遊ぶ画面: http://127.0.0.1:{app_port}/  Ctrl+C で終了します。", flush=True)
    if not args.no_browser:
        webbrowser.open(f"http://127.0.0.1:{port}/")
    try:
        app.wait()
    except KeyboardInterrupt:
        pass
    finally:
        app.terminate()


if __name__ == "__main__":
    main()
