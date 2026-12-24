"""ある時点で、プレーヤーに分かっている登場人物の情報。

設定(性格、目的、秘密など)はネタバレになるので使わない。会話に出た文章と、プレーヤーが知っている事実だけを集める。
"""

from .stories import PLAYER

MAX_LINES = 3


def known(name: str, turns: list[dict], facts: list[dict]) -> dict:
    first, speech = None, []
    for turn in turns:
        for line in filter(None, map(str.strip, turn["reply"].split("\n"))):
            if first is None and name in line:
                first = {"n": turn["n"], "text": line}
            if line.startswith(name) and line[len(name):].lstrip()[:1] in ("「", "『"):
                speech.append({"n": turn["n"], "text": line[len(name):].strip()})
    return {
        "name": name,
        "facts": [{"n": f["source"], "text": f["content"]} for f in facts
                  if PLAYER in f["knowers"] and name in f["content"]],
        "first": first,
        "speech": speech[-MAX_LINES:],
    }
