"""物語の表紙と登場人物の絵。指示文の組み立てと、画像生成 CLI の呼び出し。

指示文には、プレーヤーが最初から見てよいものだけを使う。世界観、性格、秘密、名前は渡さない。
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .instructions import instruction
from .llm import LLMError, _environment

TIMEOUT = 300
MAX_BYTES = 15_000_000
KINDS = {b"\x89PNG\r\n\x1a\n": ("png", "image/png"), b"\xff\xd8\xff": ("jpg", "image/jpeg")}

LOOK_SCHEMA = {"type": "object", "properties": {"look": {"type": "string"}}, "required": ["look"],
               "additionalProperties": False}


def image_kind(data: bytes) -> tuple[str, str] | None:
    """中身から判定した (拡張子, 種類)。扱えない形なら None。"""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return next((kind for head, kind in KINDS.items() if data.startswith(head)), None)


def draft_look(llm, story: dict, person: dict) -> str:
    parts = [("世界観", story["world"]), ("最初の呼び方", person["alias"]), ("名前", person["name"]),
             ("性格・背景", person["personality"])]
    look = llm.ask_json(instruction("character_look"), "\n\n".join(f"# {k}\n{v}" for k, v in parts if v), LOOK_SCHEMA)["look"].strip()
    if not look:
        raise LLMError("外見を考えられませんでした。外見の欄に書いてから、もう一度試してください。")
    return look


def describe(story: dict, person: dict | None, order: str, based: bool) -> str:
    """person がなければ表紙。based は、前の絵を添えて直させるときに真。"""
    values = {"STYLE": story["art_style"] or "落ち着いた色合いの、小説の挿絵",
              "ORDER": order and instruction("image_edit" if based else "image_order", ORDER=order)}
    if person:
        return instruction("image_character", LOOK=person["look"], SCENE=story["opening"][:400], **values)
    return instruction("image_cover", SCENE=story["opening"][:800], **values)


def _run(command: list[str], prompt: str, folder: str, env: dict, timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, input=prompt, cwd=folder, env=env, capture_output=True, timeout=timeout,
                              encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise LLMError(f"画像が {timeout} 秒以内にできませんでした。") from None
    except OSError as error:
        raise LLMError(f"画像を作るコマンドを動かせませんでした: {error}") from None


def _first_image(folder: Path) -> bytes | None:
    if not folder.is_dir():
        return None
    for path in sorted((p for p in folder.rglob("*") if p.is_file()), key=lambda p: -p.stat().st_mtime):
        if path.stat().st_size <= MAX_BYTES:
            data = path.read_bytes()
            if image_kind(data):
                return data
    return None


CODEX = ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
         "-s", "read-only", "--json"]
# 設定ファイルがないときに書き出す内容
DEFAULT = [{"name": "codex", "type": "codex", "command": [*CODEX, "-"], "edit": [*CODEX, "-i", "{base}", "--", "-"],
            "timeout": TIMEOUT}]


class Painter:
    """設定ファイルに書かれた、絵を作る方法。指示文を標準入力で渡し、できた画像を受け取る。

    type が folder なら {out} のフォルダーから、codex なら codex の画像置き場から受け取る。
    """

    def __init__(self, entry: dict):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
            raise ValueError("name(画面に出す名前)を書いてください")
        self.label = entry["name"].strip()
        self.type = entry.get("type", "folder")
        if self.type not in ("folder", "codex"):
            raise ValueError(f"「{self.label}」の type は、folder か codex にしてください")
        self.command, self.edit = entry.get("command"), entry.get("edit")
        needed = "--json" if self.type == "codex" else "{out}"
        for key, parts, marks in (("command", self.command, [needed]), ("edit", self.edit, [needed, "{base}"])):
            if key == "edit" and parts is None:
                continue
            if not isinstance(parts, list) or not parts or not all(isinstance(p, str) for p in parts):
                raise ValueError(f"「{self.label}」の {key} は、文字の一覧で書いてください")
            for mark in marks:
                if not any(mark in p for p in parts):
                    raise ValueError(f"「{self.label}」の {key} に {mark} がありません")
        self.timeout = entry.get("timeout", TIMEOUT)
        if type(self.timeout) is not int or not 1 <= self.timeout <= 3600:
            raise ValueError(f"「{self.label}」の timeout は、1〜3600 の秒数で書いてください")
        self.edits = self.edit is not None  # 今の絵を渡して直させられるか
        self.note = ("外見、画風、始まりの場面、注文が OpenAI に送られ、ChatGPT の利用枠を使います。" if self.type == "codex"
                     else "外見、画風、始まりの場面、注文を、このコマンドに渡します。") + (
            "" if self.edits else "今の絵は渡せないので、注文を付けても新しく描き直します。")

    def paint(self, prompt: str, base: Path | None) -> bytes:
        env = _environment()
        if self.type == "codex":
            env = {k: v for k, v in env.items() if k.upper() != "OPENAI_API_KEY"}  # サブスクのログインを使う
            prompt = instruction("image_codex", PROMPT=prompt)
        with tempfile.TemporaryDirectory(prefix="roleplay-", ignore_cleanup_errors=True) as folder:
            out = Path(folder) / "out"
            out.mkdir()
            parts = [p.replace("{out}", str(out)).replace("{base}", str(base)) for p in (self.edit if base else self.command)]
            parts[0] = shutil.which(parts[0]) or parts[0]  # .cmd や .bat も名前だけで呼べるようにする
            result = _run(parts, prompt, folder, env, self.timeout)
            data, said = _from_codex(result.stdout) if self.type == "codex" else (_first_image(out), "")
        if not data:
            reason = said[:300] or result.stderr.strip()[-300:] or "理由は不明です。"
            raise LLMError(f"「{self.label}」から画像を受け取れませんでした: {reason}")
        return data


def _from_codex(output: str) -> tuple[bytes | None, str]:
    """codex の --json の出力から、できた画像と、最後の発言を返す。"""
    thread, said = "", ""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "thread.started":
            thread = event.get("thread_id") or ""
        item = event.get("item") or {}
        said = item.get("text") or said if item.get("type") == "agent_message" else said
        said = event.get("message") or said if event.get("type") == "error" else said
    if not re.fullmatch(r"[0-9a-f-]{36}", thread):
        return None, said
    # 画像は codex の置き場にできる。この呼び出しで作られたフォルダーなので、受け取ったら片付ける
    made = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "generated_images" / thread
    data = _first_image(made)
    if data:
        shutil.rmtree(made, ignore_errors=True)
    return data, said


class Painters:
    """画面で選んだ方法で絵を作る。方法はすべて設定ファイルに書き、書き換えると次の操作から効く。

    コマンドを画面から登録できるようにはしない。ブラウザ経由で、任意のコマンドを動かされないようにするため。
    """

    def __init__(self, store, file: Path):
        self.store, self.file = store, file
        if not file.exists():
            file.write_text(json.dumps(DEFAULT, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _load(self) -> tuple[dict, str]:
        """使える方法と、設定ファイルの誤り。誤りのある項目だけを外す。"""
        options, errors = {}, []
        try:
            entries = json.loads(self.file.read_text(encoding="utf-8-sig"))
            if not isinstance(entries, list):
                raise ValueError("全体を [ ] で囲んだ一覧にしてください")
        except (OSError, ValueError) as error:
            return {}, str(error)
        for entry in entries:
            try:
                painter = Painter(entry)
                if painter.label in options:
                    raise ValueError(f"「{painter.label}」が重複しています")
                options[painter.label] = painter
            except ValueError as error:
                errors.append(str(error))
        return options, "。".join(errors)

    def _kind(self) -> str:
        """選んでいる方法。まだ選んでいなければ codex。並べ替えただけで送り先が変わらないようにする。"""
        return self.store.settings().get("painter") or DEFAULT[0]["name"]

    def state(self) -> dict:
        options, error = self._load()
        return {"kind": self._kind(), "file": str(self.file), "error": error,
                "options": [{"id": k, "label": p.label, "note": p.note} for k, p in options.items()]}

    def choose(self, kind) -> bool:
        if not isinstance(kind, str) or kind not in self._load()[0]:
            return False
        self.store.save_settings({**self.store.settings(), "painter": kind})
        return True

    def current(self) -> Painter:
        """選んでいる方法。見つからなくても、別の方法には切り替えない。送り先が変わってしまうため。"""
        kind = self._kind()
        painter = self._load()[0].get(kind)
        if not painter:
            raise LLMError(f"絵を作る方法「{kind}」が見つかりません。設定ファイルを直すか、選び直してください。")
        return painter
