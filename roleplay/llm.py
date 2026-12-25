"""LLM の呼び出し。会話や記憶は LLM の側に残さない。"""

import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

TIMEOUT = 240
LOCAL_TIMEOUT = 600  # 手元の LLM が黙っていてよい秒数。モデルの読み込みを含む
LIST_TIMEOUT = 5
MAX_TOKENS = 8192  # 手元の LLM が同じ文を繰り返して止まらなくなるのを防ぐ
REPLY_TOKENS = 2048  # 文脈の長さのうち、返事のために空けておく量
TOKENS_PER_CHAR = 0.7  # 日本語の1文字あたりのおおよそのトークン数


class LLMError(Exception):
    pass


def _environment() -> dict:
    """別の Claude セッションの設定や API キーを引き継がず、サブスクのログインを使う。"""
    keep = {"CLAUDE_CONFIG_DIR"}
    return {
        k: v
        for k, v in os.environ.items()
        if k.upper() in keep or not k.upper().startswith(("CLAUDE", "ANTHROPIC"))
    }


class Claude:
    def __init__(self, model: str | None = None):
        self.model = model or os.environ.get("ROLEPLAY_MODEL")

    def room(self, system: str) -> int | None:
        """発言ごとに渡せる文字数。None なら、アプリの上限まで渡せる。"""
        return None

    def stream(self, system: str, prompt: str, on_text) -> str:
        """返事を on_text へ少しずつ渡し、最後に全文を返す。"""
        options = ["--output-format", "stream-json", "--include-partial-messages", "--verbose"]

        def on_event(event: dict) -> None:
            if event.get("type") == "stream_event":
                delta = event["event"].get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    on_text(delta["text"])

        text = (self._run(system, prompt, options, on_event).get("result") or "").strip()
        if not text:
            raise LLMError("claude から空の返事が届きました。")
        return text

    def ask_json(self, system: str, prompt: str, schema: dict) -> dict:
        options = ["--output-format", "stream-json", "--verbose",
                   "--json-schema", json.dumps(schema, ensure_ascii=True)]
        answer = self._run(system, prompt, options, lambda _: None).get("structured_output")
        if not isinstance(answer, dict):
            raise LLMError("claude の返事を読み取れませんでした。")
        return answer

    def _run(self, system: str, prompt: str, options: list[str], on_event) -> dict:
        exe = shutil.which("claude")
        if not exe:
            raise LLMError("claude コマンドが見つかりません。")
        # 空のフォルダーで動かし、周りの CLAUDE.md などを読ませない
        with tempfile.TemporaryDirectory(prefix="roleplay-", ignore_cleanup_errors=True) as folder:
            system_file = Path(folder) / "system.txt"
            system_file.write_text(system, encoding="utf-8")
            command = [exe, "-p", "--system-prompt-file", str(system_file), "--tools=",
                       "--strict-mcp-config", "--setting-sources=", "--no-session-persistence", *options]
            if self.model:
                command += ["--model", self.model]
            with open(Path(folder) / "stderr.txt", "w+", encoding="utf-8", errors="replace") as errors:
                process = subprocess.Popen(
                    command, cwd=folder, env=_environment(), stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=errors, encoding="utf-8", errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                timed_out = threading.Event()

                def stop():
                    timed_out.set()
                    process.kill()

                timer = threading.Timer(TIMEOUT, stop)
                timer.start()
                result = None
                try:
                    try:
                        process.stdin.write(prompt)
                        process.stdin.close()
                    except OSError:
                        pass  # すぐ終了した場合。理由は下で読む
                    for line in process.stdout:
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if event.get("type") == "result":
                            result = event
                        else:
                            on_event(event)
                    process.wait()
                finally:
                    timer.cancel()
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                    process.stdout.close()
                if timed_out.is_set():
                    raise LLMError(f"claude が {TIMEOUT} 秒以内に応答しませんでした。")
                if result is None or result.get("is_error"):
                    errors.seek(0)
                    detail = (result or {}).get("result") or errors.read().strip() or "理由は不明です。"
                    raise LLMError(f"claude の呼び出しに失敗しました: {str(detail)[:400]}")
                return result


def _visible(text: str) -> str:
    """先頭の <think> から </think> までの考え中の文章を除く。"""
    text = text.lstrip()
    if text.startswith("<think>"):
        return text.partition("</think>")[2].lstrip()
    return "" if "<think>".startswith(text) else text


class LMStudio:
    """LM Studio のサーバー。url は http://ホスト:ポート の形。"""

    def __init__(self, url: str, token: str = "", model: str = ""):
        self.url, self.token, self.model = url, token, model

    def models(self) -> list[dict]:
        """会話に使えるモデル。context は、読み込み済みのときだけ分かる。"""
        connection, response = self._open("GET", "/api/v1/models", None, LIST_TIMEOUT)
        try:
            found = []
            for model in json.loads(response.read())["models"]:
                if model["type"] != "llm":
                    continue
                loaded = (model.get("loaded_instances") or [None])[0]
                found.append({
                    "id": model["key"], "name": model.get("display_name") or model["key"],
                    "instance": loaded["id"] if loaded else model["key"],
                    "context": loaded["config"]["context_length"] if loaded else None,
                })
            return found
        except (OSError, http.client.HTTPException):
            raise LLMError("LM Studio との接続が途中で切れました。") from None
        except (ValueError, KeyError, TypeError):
            raise LLMError("LM Studio のモデル一覧を読み取れませんでした。LM Studio 0.4 以降が必要です。") from None
        finally:
            connection.close()

    def room(self, system: str) -> int | None:
        context = self._model()["context"]
        return context and max(0, int((context - REPLY_TOKENS) / TOKENS_PER_CHAR) - len(system))

    def stream(self, system: str, prompt: str, on_text) -> str:
        return self._chat(system, prompt, {}, on_text)

    def ask_json(self, system: str, prompt: str, schema: dict) -> dict:
        text = self._chat(system, prompt, {"response_format": {
            "type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}}})
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None
        if not isinstance(answer, dict) or not set(schema.get("required", [])) <= set(answer):
            raise LLMError("LM Studio の返事を読み取れませんでした。別のモデルを試してください。")
        return answer

    def _model(self) -> dict:
        for model in self.models():
            if model["id"] == self.model:
                return model
        raise LLMError(f"LM Studio にモデル {self.model} が見つかりません。画面の上で選び直してください。")

    def _chat(self, system: str, prompt: str, options: dict, on_text=lambda _: None) -> str:
        model = self._model()
        # 溢れた分が黙って削られると、設定や規制が抜けたまま続いてしまう
        if model["context"] and (len(system) + len(prompt)) * TOKENS_PER_CHAR + REPLY_TOKENS > model["context"]:
            raise LLMError(f"モデルの文脈の長さ({model['context']} トークン)に収まりません。"
                           "LM Studio で Context Length を増やして読み込み直してください。")
        body = {"model": model["instance"], "stream": True, "max_tokens": MAX_TOKENS, "messages": [
            {"role": "system", "content": system}, {"role": "user", "content": prompt}], **options}
        connection, response = self._open("POST", "/v1/chat/completions", body, LOCAL_TIMEOUT)
        text, sent, finish = "", 0, None
        try:
            for line in response:
                data = line.decode("utf-8", "replace").strip().removeprefix("data:").strip()
                if not data.startswith("{"):
                    continue  # 空行、event: の行、終わりの [DONE]
                event = json.loads(data)
                if event.get("error"):
                    raise LLMError(f"LM Studio が失敗しました: {_reason(event)}")
                for choice in event.get("choices") or []:
                    text += (choice.get("delta") or {}).get("content") or ""
                    finish = choice.get("finish_reason") or finish
                visible = _visible(text)
                if len(visible) > sent:
                    on_text(visible[sent:])
                    sent = len(visible)
        except TimeoutError:
            raise LLMError(f"LM Studio が {LOCAL_TIMEOUT} 秒以上応答しませんでした。") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise LLMError("LM Studio との接続が途中で切れました。") from None
        finally:
            connection.close()
        if finish is None:
            raise LLMError("LM Studio との接続が途中で切れました。")
        if finish == "length":
            raise LLMError("LM Studio の返事が長くなりすぎて、途中で止まりました。")
        text = _visible(text).strip()
        if not text:
            raise LLMError("LM Studio から空の返事が届きました。")
        return text

    def _open(self, method: str, path: str, body: dict | None, timeout: float):
        """プロキシを通さず、別の場所への転送にも従わない。会話とトークンを指定した相手だけに送るため。"""
        parts = urlsplit(self.url)
        kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        connection = kind(parts.hostname, parts.port, timeout=LIST_TIMEOUT)
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            connection.connect()
            connection.sock.settimeout(timeout)
            connection.request(method, path, body and json.dumps(body, ensure_ascii=False).encode(), headers)
            response = connection.getresponse()
            if response.status == 200:
                return connection, response
            raw = response.read()
        except (OSError, http.client.HTTPException):
            connection.close()
            raise LLMError(f"LM Studio({self.url})に接続できません。サーバーが動いているか確認してください。") from None
        connection.close()
        if response.status in (401, 403):
            raise LLMError("LM Studio に断られました。「接続」で API トークンを確かめてください。")
        try:
            reason = _reason(json.loads(raw))
        except ValueError:
            reason = ""
        raise LLMError(f"LM Studio が失敗しました({response.status}): {reason or '理由は不明です。'}")


def _reason(body) -> str:
    error = body.get("error") if isinstance(body, dict) else None
    return str(error.get("message") if isinstance(error, dict) else error or "")[:400]


class Switch:
    """画面で選んだ LLM を、呼び出すたびに使う。失敗しても、別の LLM へ勝手に切り替えない。"""

    def __init__(self, store, claude: Claude):
        self.store, self.claude = store, claude

    def _current(self):
        chosen = self.store.settings()
        if chosen.get("kind") == "lmstudio":
            return LMStudio(chosen["url"], chosen["token"], chosen["model"])
        return self.claude

    def room(self, system: str) -> int | None:
        return self._current().room(system)

    def stream(self, system: str, prompt: str, on_text) -> str:
        return self._current().stream(system, prompt, on_text)

    def ask_json(self, system: str, prompt: str, schema: dict) -> dict:
        return self._current().ask_json(system, prompt, schema)

    def state(self) -> dict:
        """画面に出す状態。トークンそのものは返さない。"""
        chosen = self.store.settings()
        url, models, error = chosen.get("url", ""), [], ""
        if url:
            try:
                models = LMStudio(url, chosen["token"]).models()
            except LLMError as failure:
                error = str(failure)
        return {"kind": chosen.get("kind", "claude"), "model": chosen.get("model", ""), "url": url,
                "has_token": bool(chosen.get("token")), "models": models, "error": error}

    def choose(self, kind: str, model: str) -> None:
        chosen = self.store.settings()
        if kind == "lmstudio" and not (chosen.get("url") and model):
            raise LLMError("先に LM Studio へ接続してください。")
        self.store.save_settings({**chosen, "kind": kind, "model": model if kind == "lmstudio" else ""})

    def connect(self, url: str, token: str) -> None:
        """つながることを確かめてから保存する。トークンが空なら、同じ接続先のときだけ前のものを使う。"""
        chosen = self.store.settings()
        if not token and url == chosen.get("url"):
            token = chosen["token"]
        LMStudio(url, token).models()
        self.store.save_settings({**chosen, "url": url, "token": token})
