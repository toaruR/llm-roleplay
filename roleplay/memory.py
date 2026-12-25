"""会話から記憶を作る。返事を出した後に裏で動かす。"""

import threading

from .instructions import USER, instruction
from .people import names
from .prompt import FACT_SHARE, pick_facts, recent_turns, states_now, system_prompt, transcript
from .store import Conflict, NotFound

INTERVAL = 3  # 何ターンごとに事実を取り出すか
BATCH = 10  # 事実を取り出すとき、一度に読むターン数の上限
WORLD = "世の中"  # 心境の変化で、人物ではなく世界や集団を指す言葉
KEEP_TURNS = 8  # あらすじにせず、そのまま渡す直近のターン数の上限
KEEP_CHARS = 9000  # 直近の会話がこの量を超えたら、古い部分をあらすじにする
KEEP_SHARE = 0.5  # 渡せる量が少ない LLM では、そのうちこの割合を超えたらあらすじにする
AFTER_SHARE = 0.7  # あらすじにした後に残す量の、超えてはいけない量に対する割合

_STRINGS = {"type": "array", "items": {"type": "string"}}


def _object(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


FACT_SCHEMA = _object({
    "facts": {"type": "array", "items": _object(
        {"content": {"type": "string"}, "knowers": _STRINGS, "turn": {"type": "integer"}, "terms": _STRINGS,
         "thought": {"type": "boolean"}})},
    "changed": {"type": "array", "items": {"type": "integer"}},
    "learned": {"type": "array", "items": _object({"id": {"type": "integer"}, "knowers": _STRINGS})},
    "beats": {"type": "array", "items": {"type": "integer"}},
    "shifts": {"type": "array", "items": _object(
        {"subject": {"type": "string"}, "state": {"type": "string"}, "reason": {"type": "string"},
         "turn": {"type": "integer"}})},
})
SUMMARY_SCHEMA = _object({"summary": {"type": "string"}})


def _known_as(knowers, view: dict) -> list[str]:
    people = view["story"]["characters"]
    full = {f["text"]: people[f["person"]]["name"] for f in names(people)}
    own = {view["profile"]["name"], "主人公", "あなた", "私"} - {""}
    own -= {p["name"] for p in view["story"]["characters"]}
    cleaned = (USER if n.strip() in own else full.get(n.strip(), n.strip()) for n in knowers)
    return list(dict.fromkeys(n for n in cleaned if n))


def _terms(fact: dict) -> list[str]:
    terms = (t.strip() for t in fact.get("terms", []))
    return list(dict.fromkeys(t for t in terms if 0 < len(t) <= 30 and t not in fact["content"]))[:6]


def _hearts(view: dict) -> str:
    """変わったかどうかを比べるための、元の設定と今の心境。"""
    story, now = view["story"], states_now(view)
    parts = []
    for subject, label, lines in [(None, WORLD, [("変わるきっかけ", story.get("world_arc"))]), *(
            (p["name"], p["name"], [("元の性格", p.get("personality")), ("元の関係", p.get("relations")),
                                    ("変わるきっかけ", p.get("arc"))]) for p in story["characters"])]:
        state = now.get(subject or "")
        parts.append("\n".join([f"## {label}", *(f"- {k}: {v}" for k, v in lines if v),
                                f"- 今: {state['text'] if state else '元のまま'}"]))
    return "\n".join(parts)


def _shifts(answer: dict, view: dict, through: int) -> list[tuple]:
    people = {p["name"] for p in view["story"]["characters"]}
    latest = {s["subject"]: s["id"] for s in view["states"]}
    now, found = states_now(view), {}
    for shift in answer.get("shifts", []):
        text, name = shift["state"].strip(), shift["subject"].strip()
        subject = "" if name == WORLD and WORLD not in people else next(iter(_known_as([name], view)), None)
        if not text or (subject and subject not in people) or subject is None:
            continue
        if subject in now and now[subject]["text"] == text:
            continue
        source = shift["turn"] if view["remembered"] < shift["turn"] <= through else through
        found[subject] = (subject, text, shift["reason"].strip(), source, latest.get(subject))
    return list(found.values())


def _fact_prompt(view: dict, through: int, room: int | None) -> str:
    story = view["story"]
    turns = [t for t in view["turns"] if view["remembered"] < t["n"] <= through]
    waiting = _waiting(view)
    new = transcript(turns, thoughts=True)
    facts = view["facts"] if room is None else pick_facts(view["facts"], new, room * FACT_SHARE)
    return "\n\n".join([
        "# 登場人物\n" + "、".join([p["name"] for p in story["characters"]] + [USER])
        + "".join(f"\n「{p['alias']}」は{p['name']}のこと" for p in story["characters"] if p.get("alias"))
        + (f"\n{USER}の名前: {view['profile']['name']}" if view["profile"]["name"] else ""),
        "# 既にある事実\n" + ("\n".join(
            f"{f['id']}: {f['content']} [知っている人物: {'、'.join(f['knowers'])}]" for f in facts) or "なし"),
        "# 予定された出来事\n" + ("\n".join(f"{i + 1}: {story['plot'][i]}" for i in waiting) or "なし"),
        "# 心境と世の中\n" + _hearts(view),
        "# 直前までの会話(参考。ここからは記録しない)\n" + (
            transcript([t for t in view["turns"] if t["n"] <= view["remembered"]][-2:]) or "なし"),
        "# 新しい会話\n" + new,
    ])


def _waiting(view: dict) -> list[int]:
    story = view["story"]
    return [i for i in range(len(story["plot"])) if i not in view["beats"]] if story["mode"] != "seed" else []


def extract(store, llm, view: dict) -> None:
    """まだ読んでいないターンから、LLM に渡せる分だけ事実を取り出す。"""
    system = instruction("memory_facts")
    story, waiting, room = view["story"], _waiting(view), llm.room(system)
    for through in range(min(view["last"], view["remembered"] + BATCH), view["remembered"], -1):
        prompt = _fact_prompt(view, through, room)
        if room is None or len(prompt) <= room:
            break
    answer = llm.ask_json(system, prompt, FACT_SCHEMA)
    known = {f["id"] for f in view["facts"]}
    # 内心は、LLM が知っている人物を付け間違えても、プレーヤーだけのものにする
    facts = [(f["content"].strip(), [USER] if f.get("thought") else _known_as(f["knowers"], view),
              f["turn"] if view["remembered"] < f["turn"] <= through else through, _terms(f))
             for f in answer["facts"] if f["content"].strip()]
    learned = {l["id"]: _known_as(l["knowers"], view) for l in answer["learned"] if l["id"] in known}
    happened = [i for i in waiting if i + 1 in answer["beats"]]
    if story["mode"] == "must":  # 順番どおりに起きた分だけ済みにする
        happened = [i for k, i in enumerate(waiting) if happened[k:k + 1] == [i]]
    store.remember(view["id"], view["epoch"], through, facts,
                   [i for i in answer["changed"] if i in known], learned, happened,
                   _shifts(answer, view, through))


def summarize(store, llm, view: dict, through: int) -> bool:
    """through ターン目までを、LLM に渡せる分だけあらすじに加える。"""
    system = instruction("memory_summary")
    room = llm.room(system)
    turns = [t for t in recent_turns(view) if t["n"] <= through]
    while True:
        prompt = f"# これまでのあらすじ\n{view['summary']['text'] or 'なし'}\n\n# 新しい会話\n{transcript(turns)}"
        if room is None or len(prompt) <= room or len(turns) == 1:
            break
        turns.pop()
    text = llm.ask_json(system, prompt, SUMMARY_SCHEMA)["summary"].strip()
    if text:
        store.summarize(view["id"], view["epoch"], text, turns[-1]["n"], view["summary"])
    return bool(text)


def _overflow(view: dict, keep: float) -> int | None:
    """直近の会話が keep 字を超えていれば、あらすじに回す最後のターンを返す。"""
    recent = recent_turns(view)
    sizes = [len(t["player"]) + len(t["reply"]) for t in recent]
    if sum(sizes) <= keep:
        return None
    kept = 2
    while kept < min(KEEP_TURNS, len(recent)) and sum(sizes[-kept - 1:]) <= keep * AFTER_SHARE:
        kept += 1
    # まだ事実を取り出していないターンは、あらすじに回さない
    through = min(view["last"] - kept, view["remembered"])
    return through if recent[0]["n"] <= through else None


def update(store, llm, session_id: int, force: bool = False) -> None:
    """必要な分だけ記憶を更新する。前に失敗した分も、ここでまとめて読み直す。"""
    view = store.view(session_id)
    if view["last"] - view["remembered"] >= (1 if force else INTERVAL):
        while view["remembered"] < view["last"]:
            extract(store, llm, view)
            view = store.view(session_id)
    room = llm.room(system_prompt(view))
    keep = KEEP_CHARS if room is None else min(KEEP_CHARS, room * KEEP_SHARE)
    while (through := _overflow(view, keep)) is not None:
        if not summarize(store, llm, view, through):
            return
        view = store.view(session_id)


class Keeper:
    """セッションごとに1つだけ、裏で記憶を更新する。"""

    def __init__(self, store, llm):
        self.store, self.llm = store, llm
        self._lock = threading.Lock()
        self._running: dict[int, bool] = {}  # 値は、動いている間に再度頼まれたか

    def busy(self, session_id: int) -> bool:
        with self._lock:
            return session_id in self._running

    def request(self, session_id: int, force: bool = False) -> None:
        with self._lock:
            if session_id in self._running:
                self._running[session_id] = True
                return
            self._running[session_id] = False
        threading.Thread(target=self._work, args=(session_id, force), daemon=True).start()

    def _work(self, session_id: int, force: bool) -> None:
        while True:
            self._once(session_id, force)
            force = False
            with self._lock:
                if not self._running[session_id]:
                    del self._running[session_id]
                    return
                self._running[session_id] = False

    def _once(self, session_id: int, force: bool) -> None:
        try:
            epoch = self.store.view(session_id)["epoch"]
        except NotFound:
            return
        try:
            update(self.store, self.llm, session_id, force)
        except (Conflict, NotFound):
            pass  # 更新中にやり直しや修正、削除があった。次の機会に読み直す
        except Exception as error:  # 記憶の失敗で会話を止めない
            self.store.memory_failed(session_id, epoch, str(error) or type(error).__name__)
