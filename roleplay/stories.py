"""物語とプロファイルの形、AI による下書きと、注文に合わせた手直し。"""

import json
import re
import secrets

from .instructions import USER, instruction
from .llm import LLMError

MODES = {"guide": "ゆるく導く", "must": "要所は必ず起こす", "seed": "きっかけだけ"}
PACES = {"slow": "じっくり", "normal": "ふつう", "fast": "速い"}  # 1回の返事で話を進める速さ
EXTRAS = {"none": "出さない", "allow": "必要なら出してよい"}  # 登場人物にいない脇役(モブ)
KINDS = ["世界のルール", "プレーヤーの行動制限", "描写の範囲", "語り方の決まり"]
TARGETS = ["物語全体", "世界観", "展開"]

STORY_TEXT = ["title", "world", "opening", "player_role", "narrator_voice", "narrator_length", "art_style",
              "world_arc"]
CHARACTER_TEXT = ["name", "alias", "look", "personality", "voice", "length", "sample", "goal", "relations", "arc"]
PROFILE_TEXT = ["label", "name", "persona"]
LIMIT = 8000


class Invalid(Exception):
    pass


def new_key() -> str:
    return secrets.token_hex(4)


def _text(source: dict, key: str) -> str:
    value = source.get(key) or ""
    if not isinstance(value, str):
        raise Invalid(f"{key} は文字で入力してください。")
    if len(value) > LIMIT:
        raise Invalid(f"{key} が長すぎます({LIMIT} 字まで)。")
    return value.strip()


def _list(source: dict, key: str, limit: int = 100) -> list:
    value = source.get(key) or []
    if not isinstance(value, list) or len(value) > limit:
        raise Invalid(f"{key} の形が正しくありません。")
    return value


def _lines(source: dict, key: str) -> list[str]:
    return [t for t in (_text({"v": item}, "v") for item in _list(source, key)) if t]


def clean_story(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise Invalid("物語の形が正しくありません。")
    story = {key: _text(raw, key) for key in STORY_TEXT}
    if not story["title"]:
        raise Invalid("題名を入力してください。")
    if not story["opening"]:
        raise Invalid("始まりの場面を入力してください。")
    story["plot"] = _lines(raw, "plot")
    story["mode"] = raw.get("mode") if raw.get("mode") in MODES else "guide"
    story["pace"] = raw.get("pace") if raw.get("pace") in PACES else "normal"
    story["extras"] = raw.get("extras") if raw.get("extras") in EXTRAS else "none"
    story["characters"] = []
    for item in _list(raw, "characters", 30):
        if not isinstance(item, dict):
            raise Invalid("登場人物の形が正しくありません。")
        person = {key: _text(item, key) for key in CHARACTER_TEXT}
        person["secrets"] = _lines(item, "secrets")
        if not person["name"]:
            raise Invalid("登場人物の名前を入力してください。")
        # 名前を変えても絵が外れないようにするための目印
        key = item.get("key")
        used = {p["key"] for p in story["characters"]}
        person["key"] = key if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{8}", key) and key not in used else new_key()
        story["characters"].append(person)
    names = [p["name"] for p in story["characters"]]
    if len(set(names)) != len(names) or USER in names:
        raise Invalid(f"登場人物の名前は重複できません。「{USER}」も使えません。")
    story["rules"] = []
    for item in _list(raw, "rules"):
        if not isinstance(item, dict):
            raise Invalid("規制の形が正しくありません。")
        text = _text(item, "text")
        if text:
            target = item.get("target")
            story["rules"].append({
                "target": target if target in TARGETS + names else TARGETS[0],
                "kind": item.get("kind") if item.get("kind") in KINDS else KINDS[0],
                "text": text,
            })
    return story


def clean_profile(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise Invalid("プロファイルの形が正しくありません。")
    profile = {key: _text(raw, key) for key in PROFILE_TEXT}
    if not profile["label"]:
        raise Invalid("表示名を入力してください。")
    return profile


def _object(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


_STRING = {"type": "string"}
_STRINGS = {"type": "array", "items": _STRING}
STORY_SCHEMA = _object({
    **{key: _STRING for key in STORY_TEXT},
    "plot": _STRINGS,
    "mode": {"type": "string", "enum": list(MODES)},
    "pace": {"type": "string", "enum": list(PACES)},
    "extras": {"type": "string", "enum": list(EXTRAS)},
    "characters": {"type": "array", "items": _object(
        {**{key: _STRING for key in CHARACTER_TEXT}, "secrets": _STRINGS})},
    "rules": {"type": "array", "items": _object(
        {"target": _STRING, "kind": {"type": "string", "enum": KINDS}, "text": _STRING})},
})


def draft(llm, request: str) -> dict:
    answer = llm.ask_json(instruction("story_draft", ITEMS=instruction("story_items")), f"要望:\n{request}", STORY_SCHEMA)
    return clean_story(answer)


def _partial(properties: dict, required: list[str]) -> dict:
    return {**_object(properties), "required": required}


_PERSON = STORY_SCHEMA["properties"]["characters"]["items"]["properties"]
_FIELDS = {k: v for k, v in STORY_SCHEMA["properties"].items() if k != "characters"}
_EDITS = {"type": "array", "items": _partial({"number": {"type": "integer"}, **_PERSON}, ["number"])}
_NOTE = {"note": _STRING}
REVISE_SCHEMA = _object({
    "fields": _partial(_FIELDS, []),
    "characters": _EDITS,
    "add": {"type": "array", "items": _object(_PERSON)},
    "remove": {"type": "array", "items": {"type": "integer"}},
    **_NOTE,
})
PERSON_SCHEMA = _object({"change": _partial({k: v for k, v in _PERSON.items() if k != "name"}, []), **_NOTE})


def revise(llm, raw: dict, request: str, number: int | None = None) -> dict:
    """注文に合わせて直した設定と、変更の説明を返す。保存はしない。number は 1 から始まる人物の番号。"""
    story = clean_story(raw)
    people = story["characters"]
    if number is not None and not 1 <= number <= len(people):
        raise Invalid("直す登場人物が見つかりません。")
    shown = {**story, "characters": [{"number": i, **{k: v for k, v in p.items() if k != "key"}}
                                     for i, p in enumerate(people, 1)]}
    parts = [f"# 今の設定\n{json.dumps(shown, ensure_ascii=False, indent=1)}"]
    if number is not None:
        parts.append(f"# 直す人物\n{number}: {people[number - 1]['name']}")
    parts.append(f"# 注文\n{request}")
    system = instruction("story_revise", ITEMS=instruction("story_items"))
    if number is not None:
        answer = llm.ask_json(f"{system}\n{instruction('story_revise_one')}", "\n\n".join(parts), PERSON_SCHEMA)
        change = {k: v for k, v in answer["change"].items() if k in _PERSON and k != "name"}
        result = {**story, "characters": [{**p, **change} if i == number else p for i, p in enumerate(people, 1)]}
    else:
        answer = llm.ask_json(f"{system}\n{instruction('story_revise_all')}", "\n\n".join(parts), REVISE_SCHEMA)
        result = _apply(story, answer)
    try:
        return {"story": clean_story(result), "note": answer["note"].strip()}
    except Invalid as error:
        raise LLMError(f"AI の案を設定に反映できませんでした。もう一度試してください。({error})") from error


def _apply(story: dict, answer: dict) -> dict:
    edits = {}
    for edit in answer["characters"]:
        edits.setdefault(edit["number"], {}).update({k: v for k, v in edit.items() if k in _PERSON})
    removed = set(answer["remove"])
    people, renamed = [], {}
    for i, person in enumerate(story["characters"], 1):
        if i in removed:
            continue
        people.append({**person, **edits.get(i, {})})
        renamed[person["name"]] = people[-1]["name"].strip()
    result = {**story, **{k: v for k, v in answer["fields"].items() if k in _FIELDS},
              "characters": people + answer["add"]}
    # 規制の対象が古い名前のままなら、新しい名前に付け替える。いなくなった人物への規制は外す
    names = {p["name"].strip() for p in result["characters"]}
    rules = []
    for rule in result["rules"]:
        target = rule["target"]
        if target not in names and target in renamed:
            target = renamed[target]
        elif target not in names and target in {p["name"] for p in story["characters"]}:
            continue
        rules.append({**rule, "target": target})
    return {**result, "rules": rules}
