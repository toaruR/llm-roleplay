"""claude CLI の呼び出し。会話や記憶は CLI 側に残さない。"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

TIMEOUT = 240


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
    name = "claude"

    def __init__(self, model: str | None = None):
        self.model = model or os.environ.get("ROLEPLAY_MODEL")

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
