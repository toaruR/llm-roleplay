"""返事を書かせるための指示文の組み立てと、過去の会話の検索。"""

import math
import re
import unicodedata
from collections import Counter
from functools import lru_cache

from .instructions import USER, instruction
from .people import partly_known

MAX_FACTS = 80
FACT_SHARE = 0.4  # 渡せる量のうち、事実に使ってよい割合
MAX_FOUND = 3
FOUND_CHARS = 700
ANSWER_CHARS = 3000  # 質問への答えのうち、新しいものから渡す量
MIN_RECENT = 4  # 検索結果を減らしてでも残す、直近のターン数
PROMPT_CHARS = 40_000
# 展開の速さごとの、指示文と、「要所は必ず起こす」で出来事の間に空けるターン数
PACES = {"slow": ("pace_slow", "3〜6"), "normal": ("pace_normal", "2〜4"), "fast": ("pace_fast", "1〜2")}


def _block(title: str, text: str) -> str:
    return f"# {title}\n{text}" if text else ""


def system_prompt(view: dict, ask: bool = False) -> str:
    """ターンごとに変わらない部分。ask なら質問に答える役にし、ネタバレになる人物の設定を渡さない。"""
    story, profile = view["story"], view["profile"]
    people = []
    for person in story["characters"]:
        lines = [f"## {person['name']}"]
        for key, label in (("look", "外見"), ("personality", "性格・背景"), ("voice", "口調"), ("sample", "台詞の例"),
                           ("goal", "目的"), ("relations", "関係")):
            if person.get(key) and (key == "look" or not ask):  # 前の版で始めたセッションには、ない項目がある
                lines.append(f"- {label}: {person[key]}")
        people.append("\n".join(lines))
    player = [f"- {label}: {text}" for label, text in (
        ("物語の中での立場", story["player_role"]), ("名前", profile["name"]), ("人物像", profile["persona"])) if text]
    if player:
        player.append("- 立場と人物像が食い違うときは、立場を優先する。")
    names = {p["name"] for p in story["characters"]}
    rules = [f"- [{r['target']} / {r['kind']}] {r['text']}" for r in story["rules"] if not (ask and r["target"] in names)]
    return "\n\n".join(filter(None, [
        instruction("ask" if ask else "narrator"), f"# 物語\n題名: {story['title']}", _block("世界観", story["world"]),
        _block("登場人物", "\n\n".join(people)), _block(USER, "\n".join(player)),
        _block("この物語の規制", "\n".join(rules)),
    ]))


def states_now(view: dict) -> dict[str, dict]:
    """人物ごとの今の心境と、今の世の中(目印は空)。始めたときから変わっていないものは含めない。"""
    latest = {s["subject"]: s for s in view["states"]}
    return {subject: s for subject, s in latest.items() if s["text"]}


def _hearts(view: dict, known: dict) -> str:
    """心境と世の中の今と、この先に変わるきっかけ。設定と食い違うので、設定より後ろで渡す。"""
    story, now = view["story"], states_now(view)
    parts = []
    for subject, label, arc in [("", "世の中", story.get("world_arc")),
                                *((p["name"], known.get(p["name"], p["name"]), p.get("arc")) for p in story["characters"])]:
        if subject in now or arc:
            state = now.get(subject)
            parts.append(f"## {label}\n- 今: " + (f"{state['text']}(ターン{state['source']}から)" if state else "設定のまま")
                         + (f"\n- 変わるきっかけ: {arc}" if arc else ""))
    return "\n".join(parts)


def _manner(story: dict, known: dict) -> str:
    """口調と文章量。設定の中に置くと守られにくいので、返事を書く直前に渡す。"""
    lines = [("地の文の口調", story.get("narrator_voice")), ("地の文の量(返事全体の合計)", story.get("narrator_length"))]
    lines += [(f"{known.get(p['name'], p['name'])}の台詞の量", p.get("length")) for p in story["characters"]]
    return "\n".join(f"- {label}: {text}" for label, text in lines if text)


def _pace(story: dict) -> tuple[str, str]:
    return PACES[story.get("pace", "normal")]  # 前の版で始めたセッションには、ない


def _plot(view: dict) -> str:
    story = view["story"]
    if story["mode"] == "seed" or not story["plot"]:
        return ""
    lines = [instruction(f"plot_{story['mode']}", GAP=_pace(story)[1])]
    for i, beat in enumerate(story["plot"]):
        lines.append(f"{i + 1}. [{'済み' if i in view['beats'] else 'まだ'}] {beat}")
    return "\n".join(lines)


# 台詞の「」か、展開の指示の【展開：】か、内心の（）。指示と内心は、閉じ忘れたら最後までとみなし、台詞や行動として漏れないようにする。
# 画面の色分け(static/app.js の MARKS)と同じ形にしておく。
MARKS = re.compile(r"「[^」]*」|【展開[：:][^】]*(?:】|$)|[（(](?:[^（()）]|[（(][^（()）]*[）)])*(?:[）)]|$)")


def split_player(text: str) -> tuple[str, str, str]:
    """プレーヤーの入力を、登場人物に伝わる部分、内心、展開の指示に分ける。台詞の中の記号は台詞のまま残す。"""
    thoughts, leads = [], []

    def take(match: re.Match) -> str:
        if match[0][0] == "「":
            return match[0]
        if match[0][0] == "【":
            leads.append(re.sub(r"^【展開[：:]|】$", "", match[0]).strip())
            return "\n"
        thoughts.append(re.sub(r"^[（(]|[）)]$", "", match[0]).strip())
        return "\n"

    shown = MARKS.sub(take, text)
    return re.sub(r"\s*\n\s*", "\n", shown).strip(), " / ".join(t for t in thoughts if t), "\n".join(t for t in leads if t)


def _said(text: str) -> str:
    """プレーヤーの発言を、内心を分けて書く。"""
    shown, thoughts, _ = split_player(text)
    return (shown or "(何も言わず、何もしない)") + (f"\n{USER}の内心(誰にも伝わらない): {thoughts}" if thoughts else "")


def transcript(turns: list[dict], thoughts: bool = False) -> str:
    """会話の記録。内心は、頼まれたときだけ入れる。展開の指示は、結果が返事に出ているので入れない。"""
    parts = []
    for turn in turns:
        parts.append(f"[ターン{turn['n']}]")
        player = _said(turn["player"]) if thoughts and turn["player"] else split_player(turn["player"])[0]
        if player:
            parts.append(f"{USER}: {player}")
        parts.append(turn["reply"])
    return "\n".join(parts)


@lru_cache(maxsize=4096)
def _grams(text: str) -> Counter:
    """2文字ずつの組の数。助詞などを拾わないよう、ひらがなだけの組は除く。"""
    grams = Counter()
    for word in re.findall(r"\w+", unicodedata.normalize("NFKC", text).lower()):
        grams.update(g for g in (word[i:i + 2] for i in range(len(word) - 1)) if not re.fullmatch(r"[ぁ-ゖー]+", g))
    return grams


def rank(query: str, texts: list[str]) -> list[int]:
    """BM25 で、query に近い順の位置を返す。同点なら新しいもの、つまり後ろを先にする。一致しないものは含めない。"""
    documents = [_grams(text) for text in texts]
    sizes = [sum(d.values()) for d in documents]
    average = sum(sizes) / len(sizes) if any(sizes) else 1
    scores = [0.0] * len(texts)
    for gram in _grams(query):
        hits = sum(gram in d for d in documents)
        rarity = math.log(1 + (len(documents) - hits + 0.5) / (hits + 0.5))
        for i, d in enumerate(documents):
            if gram in d:
                scores[i] += rarity * d[gram] * 2.2 / (d[gram] + 1.2 * (0.25 + 0.75 * sizes[i] / average))
    return sorted((i for i, s in enumerate(scores) if s > 0), key=lambda i: (-scores[i], -i))


def _fact_texts(facts: list[dict]) -> list[str]:
    return ["\n".join([f["content"], *f["terms"]]) for f in facts]


def _search(view: dict, old: list[dict], player: str, query: str) -> list[dict]:
    """関係しそうな過去のターン。複数の探し方の順位を混ぜる(RRF)。

    会話に出ない言い方で聞かれても、事実に付けた別の言い方から、その事実が生まれたターンにたどり着ける。
    """
    texts = [split_player(t["player"])[0] + "\n" + t["reply"] for t in old]
    place = {t["n"]: i for i, t in enumerate(old)}
    facts = [f for f in view["facts"] if f["source"] in place and f["source"] > 0]
    by_fact = list(dict.fromkeys(place[facts[i]["source"]] for i in rank(player, _fact_texts(facts))))
    scores: dict[int, float] = {}
    # 今の発言を主に、直前の返事は補助に使う
    for weight, order in ((1, rank(player, texts)), (1, by_fact), (0.3, rank(query, texts))):
        for position, i in enumerate(order):
            scores[i] = scores.get(i, 0) + weight / (60 + position)
    best = sorted(scores, key=lambda i: (-scores[i], -i))[:MAX_FOUND]
    return [{**old[i], "player": old[i]["player"][:FOUND_CHARS], "reply": old[i]["reply"][:FOUND_CHARS]}
            for i in sorted(best)]


def recent_turns(view: dict) -> list[dict]:
    return [t for t in view["turns"] if t["n"] > view["summary"]["through"]]


def pick_facts(facts: list[dict], query: str, chars: float, count: int | None = None) -> list[dict]:
    """関係するもの、手で直したもの、新しいものの順に、chars 字と count 件に収まるだけ選ぶ。"""
    order = rank(query, _fact_texts(facts))
    order += [i for i, f in enumerate(facts) if f["manual"]]
    order += range(len(facts) - 1, -1, -1)
    kept = []
    for i in list(dict.fromkeys(order))[:count]:
        chars -= len(facts[i]["content"]) + len("、".join(facts[i]["knowers"])) + 25  # 25 は番号や見出しの分
        if chars < 0:
            break
        kept.append(i)
    return [facts[i] for i in sorted(kept)]


def _answers(view: dict) -> str:
    """語り手が質問に答えた内容。古いものから外す。"""
    kept, chars = [], ANSWER_CHARS
    for q in reversed(view["questions"]):
        text = f"- 問い: {q['question']}\n  答え: {q['answer']}"
        chars -= len(text)
        if chars < 0:
            break
        kept.insert(0, text)
    return "\n".join(kept)


def turn_prompt(view: dict, player: str, room: int | None = None, before: str = "", order: str = "",
                ask: bool = False) -> str:
    """order があれば、前の返事 before を注文に合わせて書き直させる。ask なら、player は語り手への質問。
    質問のときは、明かすなと指示しても LLM が秘密を話すので、プレーヤーが知らない事実、この先の展開、心境を渡さない。

    ターンごとに変わる部分。長すぎるときは、古い直近の会話から減らし、減らした分は検索で補う。"""
    limit = PROMPT_CHARS if room is None else min(room, PROMPT_CHARS)
    recent = recent_turns(view)
    query = player + "\n" + (recent[-1]["reply"] if recent else "")
    facts = "\n".join(
        f"- (ターン{f['source']}) {f['content']} [知っている人物: {'、'.join(f['knowers']) or 'なし'}]"
        for f in pick_facts([f for f in view["facts"] if not ask or USER in f["knowers"]], query, limit * FACT_SHARE, MAX_FACTS))

    known = dict(partly_known(view["story"]["characters"], view["turns"]))
    hidden = "\n".join(f"- {name} → {now}" for name, now in known.items())
    hearts = _block("心境と世の中の今(設定より優先)", _hearts(view, known))
    manner = _block("今回の返事の書き方(必ず守る)", _manner(view["story"], known))

    answers = _block("語り手が答えた設定", _answers(view))
    lead = "" if ask else split_player(player)[2]

    extras = "extras_allow" if view["story"].get("extras") == "allow" else "extras_none"

    ending = [
        f"# 今回の質問\n{player}",
        "この質問に答えてください。物語の続きは書かないでください。\n"
        f"会話に出ておらず、{USER}の立場でも知らない真相は、「世界観」に書いてあっても明かさないでください。",
    ] if ask else [
        f"# 今回の{USER}の発言\n{_said(player)}",
        order and _block("前に書いた返事(作り直す)", before),
        _block("登場人物にいない人物(モブ)", instruction(extras)),
        hearts,
        manner,
        # 注文や展開の指示があるときは、どこまで進めるかをそちらで決める
        "" if order or lead else _block("展開の速さ(必ず守る)", instruction(_pace(view["story"])[0])),
        lead and _block("展開の指示(必ず起こす)", lead) + "\n\n" + instruction("reply_lead"),
        _block("作り直しの注文(必ず守る)", order),
        instruction("reply_again") if order else "この発言に続く場面を書いてください。",
    ]

    def build() -> str:
        return "\n\n".join(filter(None, [
            _block("展開", "" if ask else _plot(view)),
            _block("名前がすべては分かっていない人物", hidden),
            _block("あらすじ", view["summary"]["text"]),
            _block("覚えていること", facts),
            _block("関係しそうな過去の会話(抜粋)", transcript(found)),
            _block("直近の会話", transcript(recent)),
            answers,
            *ending,
        ]))

    count = MAX_FOUND
    while True:
        found = _search(view, view["turns"][:len(view["turns"]) - len(recent)], player, query)[:count]
        text = build()
        if len(text) <= limit:
            return text
        if len(recent) > MIN_RECENT or (not found and len(recent) > 2):
            recent = recent[1:]
        elif found:
            count = len(found) - 1
        else:
            return text
