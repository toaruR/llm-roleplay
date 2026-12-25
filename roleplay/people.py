"""登場人物の名前の見分け方と、ある時点でプレーヤーに分かっている情報。

設定(性格、目的、秘密など)はネタバレになるので使わない。会話に出た文章と、プレーヤーが知っている事実だけを集める。
"""

import re

from .instructions import USER

MAX_LINES = 3
KINDS = ("ァ-ヺー", "一-鿿々", "A-Za-z")


def _split(name: str) -> list[str]:
    """「久住 冬彦」から、続けて書いた形、姓、名を作る。"""
    parts = [p for p in re.split(r"[\s・=＝]+", name) if p]
    return [name, *dict.fromkeys(["".join(parts), *parts])]


def _pattern(text: str) -> str | None:
    """文章の中から探す正規表現。画面でも使う。「ガクガク」のように、同じ種類の文字が続く語の一部は拾わない。

    「灯」のような1文字は「灯り」と区別できないので探さない。
    """
    if len(text) < 2:
        return None
    before, after = (next((k for k in KINDS if re.match(f"[{k}]", c)), "") for c in (text[0], text[-1]))
    return (f"(?<![{before}])" if before else "") + re.escape(text) + (f"(?![{after}])" if after else "")


def names(characters: list[dict]) -> list[dict]:
    """人物を指す書き方を長い順に返す。person は人物の位置、alias は名前が分かるまでの呼び方かどうか。"""
    found = []
    for i, person in enumerate(characters):
        found += [{"text": t, "person": i, "alias": False} for t in dict.fromkeys(_split(person["name"]))]
        if person.get("alias"):
            found.append({"text": person["alias"], "person": i, "alias": True})
    full = {p["name"] for p in characters}
    owners = {f["text"]: {g["person"] for g in found if g["text"] == f["text"]} for f in found}
    # 兄弟の姓のように、誰のことか決まらない書き方は使わない
    kept = [f for f in found if len(owners[f["text"]]) == 1 or characters[f["person"]]["name"] == f["text"] in full]
    return [{**f, "pattern": _pattern(f["text"])} for f in sorted(kept, key=lambda f: -len(f["text"]))]


def _speaks(form: dict, line: str) -> bool:
    return line.startswith(form["text"]) and line[len(form["text"]):].lstrip()[:1] in ("「", "『")


def _mentions(form: dict, line: str) -> bool:
    return _speaks(form, line) or bool(form["pattern"] and re.search(form["pattern"], line))


def _lines(turn: dict) -> list[str]:
    return [line for line in map(str.strip, turn["reply"].split("\n")) if line]


def shown(characters: list[dict], turns: list[dict]) -> list[str | None]:
    """会話に出た範囲での、人物ごとの名前。姓だけが出たなら姓になる。まだ出ていなければ None。"""
    result: list[str | None] = [None] * len(characters)
    lines = [line for turn in turns for line in _lines(turn)]
    for form in names(characters):  # 長い順なので、最初に見つかったものが最も詳しい
        if not form["alias"] and result[form["person"]] is None and any(_mentions(form, line) for line in lines):
            result[form["person"]] = form["text"]
    return result


def partly_known(characters: list[dict], turns: list[dict]) -> list[tuple[str, str]]:
    """名前がすべては分かっていない人物の、(正式な名前, 今の書き方)。呼び方が決めてある人物だけが対象。"""
    return [(p["name"], name or p["alias"]) for p, name in zip(characters, shown(characters, turns))
            if p.get("alias") and name not in _split(p["name"])[:2]]


def known(index: int, characters: list[dict], turns: list[dict], facts: list[dict]) -> dict:
    forms = names(characters)
    own = [f for f in forms if f["person"] == index]
    labels = [name or p.get("alias") or p["name"] for name, p in zip(shown(characters, turns), characters)]

    def hide(text: str) -> str:
        """記憶は正式な名前で書いてあるので、まだ分かっていない名前を、分かっている呼び方に直す。"""
        hidden = {f["text"]: labels[f["person"]] for f in forms if not f["alias"] and f["pattern"]}
        patterns = [f["pattern"] for f in forms if f["text"] in hidden]
        return re.sub("|".join(patterns), lambda m: hidden[m[0]], text) if patterns else text

    first, speech = None, []
    for turn in turns:
        for line in _lines(turn):
            if first is None and any(_mentions(f, line) for f in own):
                first = {"n": turn["n"], "text": line}
            speaker = next((f for f in own if _speaks(f, line)), None)
            if speaker:
                speech.append({"n": turn["n"], "text": line[len(speaker["text"]):].strip()})
    return {
        "name": labels[index],
        "facts": [{"n": f["source"], "text": hide(f["content"])} for f in facts
                  if USER in f["knowers"] and any(_mentions(g, f["content"]) for g in own)],
        "first": first,
        "speech": speech[-MAX_LINES:],
    }
