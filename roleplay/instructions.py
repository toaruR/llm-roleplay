"""LLM への指示文。prompts フォルダーのファイルから読む。"""

import re
from pathlib import Path

from .llm import LLMError

USER = "プレーヤー"  # 指示文の {USER} に入る呼び方。記憶の「知っている人物」にも、この言葉で保存する
FOLDER = Path(__file__).parent / "prompts"


def instruction(name: str, **values: str) -> str:
    """指示文を読み、{USER} などを置き換える。毎回読むので、書き換えると次の呼び出しから効く。

    差し込む文章の中の {USER} は置き換えない。中身が空の差し込みだけの行は、行ごと消す。
    """
    values = {"USER": USER, **values}
    path = FOLDER / f"{name}.md"
    try:
        text = path.read_text(encoding="utf-8-sig").strip("\n")
    except (OSError, UnicodeDecodeError) as error:
        raise LLMError(f"指示文 {path.name} を読めませんでした: {error}") from None
    unknown = [n for n in re.findall(r"\{([A-Z]+)\}", text) if n not in values]
    if unknown:
        raise LLMError(f"指示文 {path.name} の {{{unknown[0]}}} は使えません。")
    lines = [line for line in text.split("\n") if not (re.fullmatch(r"\{[A-Z]+\}", line) and not values[line[1:-1]])]
    return re.sub(r"\{([A-Z]+)\}", lambda m: values[m[1]], "\n".join(lines))
