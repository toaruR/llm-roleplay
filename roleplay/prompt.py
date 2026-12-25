"""返事を書かせるための指示文の組み立てと、過去の会話の検索。"""

import math
import re
import unicodedata
from collections import Counter
from functools import lru_cache

from .people import partly_known
from .stories import PLAYER

MAX_FACTS = 80
FACT_SHARE = 0.4  # 渡せる量のうち、事実に使ってよい割合
MAX_FOUND = 3
FOUND_CHARS = 700
MIN_RECENT = 4  # 検索結果を減らしてでも残す、直近のターン数
PROMPT_CHARS = 40_000

MODE_RULES = {
    "guide": "プレーヤーの行動を優先しながら、下の出来事が起きる方向へ自然に寄せる。無理に起こさない。順番は前後してよい。",
    "must": "間は自由でよいが、下の出来事を順番どおりに必ず起こす。飛ばしたり、順番を入れ替えたりしない。"
            "次に起こすのは、まだ起きていない先頭の出来事だけ。前の出来事や始まりの場面から 3〜6 ターンほど空け、"
            "その間はプレーヤーのしていることを描き、流れに合うところで起こす。立て続けに起こさない。",
}

NARRATOR = f"""あなたはロールプレイの語り手です。地の文と、すべての登場人物の台詞を日本語で書きます。
{PLAYER}は物語の中で自由に振る舞います。その言動を受け止め、世界と登場人物の反応を返してください。

# 語り方
- {PLAYER}の台詞、行動、気持ち、選択を勝手に書かない。{PLAYER}が動ける余地を残して止める。
  今回の発言は既に画面に出ているので、その中の台詞を繰り返さず、続きから書く。
- 今回の発言では、「」の中が{PLAYER}の台詞、それ以外は行動。「」がなくても、話しかける言葉だと分かるものは台詞として読む。
- 「{PLAYER}の内心」は、口にも顔にも出していない考えや気持ち。登場人物は誰も気づかない。内心に答える、言い当てる、
  内心を知っているような台詞や仕草をする、のどれも書かない。地の文の雰囲気に、それとなく映すだけにする。
- 地の文は{PLAYER}の視点で書く。{PLAYER}に見えるもの、聞こえるもの、既に知っていることだけを書く。
  登場人物の過去、考え、気持ち、目的、嘘は、設定にあっても地の文で説明しない。表情、仕草、声、台詞など、
  外から分かる形で表す。{PLAYER}のいない場所の出来事は書かない。{PLAYER}を指すときは「あなた」と書く。
- 台詞は 名前「台詞」 の形で書き、地の文とは行を分ける。その場にいる人物だけが話す。
  名前は「登場人物」の見出しどおりに書き、省略しない。ただし、次の人物は除く。
- 「名前がすべては分かっていない人物」に載っている人物は、地の文でも台詞の前でも、→ の右の書き方だけを使う。
  {PLAYER}にまだ伝わっていない名前は、姓だけ、名だけでも書かない。
  名乗る、誰かに名前を呼ばれるなどで名前が台詞に出たら、その後は、台詞に出た部分だけで書く。
  「山田だ」と名乗ったなら、同じ返事の続きから「山田」と書き、下の名前は付けない。
  名前は隠し続けず、初対面の会話の自然な流れで伝える。{PLAYER}に尋ねられたら、隠す事情がない限り名乗らせる。
- 登場人物の性格と口調を守り、互いに混ぜない。全員を毎回話させる必要はない。
- 1回の返事は 150〜400 字を目安にし、場面を少しだけ進める。同じ言い回しや展開を繰り返さない。
- 記号での装飾、見出し、箇条書き、選択肢の提示、設定やルールの説明はしない。物語の文章だけを書く。

# 記憶の扱い
- 「覚えていること」と「あらすじ」は、実際に起きた出来事として必ず守る。食い違うときは、新しいターンのほうを正しいとする。
- 各事実には、知っている人物が付いている。知らない人物には、その内容を話させない。知っているような素振りもさせない。
- 登場人物が事実を知るのは、その場にいたとき、誰かに聞いたとき、自分で気づいたときだけ。
- 記憶にない過去のことを聞かれたら、作り話で断定せず、覚えていない、知らないと答えさせる。

# 規制
- 規制は最優先で守る。展開と食い違うときも、規制を優先する。
- {PLAYER}が制限に反する行動をしたら、断りや説明はせず、物語の中の失敗や障害として描く。"""


def _block(title: str, text: str) -> str:
    return f"# {title}\n{text}" if text else ""


def system_prompt(view: dict) -> str:
    """ターンごとに変わらない部分。"""
    story, profile = view["story"], view["profile"]
    people = []
    for person in story["characters"]:
        lines = [f"## {person['name']}"]
        for key, label in (("look", "外見"), ("personality", "性格・背景"), ("voice", "口調"), ("sample", "台詞の例"),
                           ("goal", "目的"), ("relations", "関係")):
            if person.get(key):  # 前の版で始めたセッションには、ない項目がある
                lines.append(f"- {label}: {person[key]}")
        people.append("\n".join(lines))
    player = [f"- {label}: {text}" for label, text in (
        ("物語の中での立場", story["player_role"]), ("名前", profile["name"]), ("人物像", profile["persona"])) if text]
    if player:
        player.append("- 立場と人物像が食い違うときは、立場を優先する。")
    rules = [f"- [{r['target']} / {r['kind']}] {r['text']}" for r in story["rules"]]
    return "\n\n".join(filter(None, [
        NARRATOR, f"# 物語\n題名: {story['title']}", _block("世界観", story["world"]),
        _block("登場人物", "\n\n".join(people)), _block(PLAYER, "\n".join(player)),
        _block("この物語の規制", "\n".join(rules)),
    ]))


def _plot(view: dict) -> str:
    story = view["story"]
    if story["mode"] not in MODE_RULES or not story["plot"]:
        return ""
    lines = [MODE_RULES[story["mode"]],
             "直近の会話で既に起きた出来事は、印がなくても繰り返さない。まだの出来事を、先に明かさない。"]
    for i, beat in enumerate(story["plot"]):
        lines.append(f"{i + 1}. [{'済み' if i in view['beats'] else 'まだ'}] {beat}")
    return "\n".join(lines)


# 台詞の「」か、内心の（）。内心は、閉じ忘れたら最後までとみなし、台詞や行動として漏れないようにする。
# 画面の色分け(static/app.js の MARKS)と同じ形にしておく。
MARKS = re.compile(r"「[^」]*」|[（(](?:[^（()）]|[（(][^（()）]*[）)])*(?:[）)]|$)")


def split_thoughts(text: str) -> tuple[str, str]:
    """プレーヤーの発言を、登場人物に伝わる部分と、内心に分ける。台詞の中の（）は台詞のまま残す。"""
    thoughts = []

    def take(match: re.Match) -> str:
        if match[0][0] == "「":
            return match[0]
        thoughts.append(re.sub(r"^[（(]|[）)]$", "", match[0]).strip())
        return "\n"

    shown = MARKS.sub(take, text)
    return re.sub(r"\s*\n\s*", "\n", shown).strip(), " / ".join(t for t in thoughts if t)


def _said(text: str) -> str:
    """プレーヤーの発言を、内心を分けて書く。"""
    shown, thoughts = split_thoughts(text)
    return (shown or "(何も言わず、何もしない)") + (f"\n{PLAYER}の内心(誰にも伝わらない): {thoughts}" if thoughts else "")


def transcript(turns: list[dict], thoughts: bool = False) -> str:
    """会話の記録。内心は、頼まれたときだけ入れる。"""
    parts = []
    for turn in turns:
        parts.append(f"[ターン{turn['n']}]")
        player = _said(turn["player"]) if thoughts and turn["player"] else split_thoughts(turn["player"])[0]
        if player:
            parts.append(f"{PLAYER}: {player}")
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
    texts = [split_thoughts(t["player"])[0] + "\n" + t["reply"] for t in old]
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


def turn_prompt(view: dict, player: str, room: int | None = None) -> str:
    """ターンごとに変わる部分。長すぎるときは、古い直近の会話から減らし、減らした分は検索で補う。"""
    limit = PROMPT_CHARS if room is None else min(room, PROMPT_CHARS)
    recent = recent_turns(view)
    query = player + "\n" + (recent[-1]["reply"] if recent else "")
    facts = "\n".join(
        f"- (ターン{f['source']}) {f['content']} [知っている人物: {'、'.join(f['knowers']) or 'なし'}]"
        for f in pick_facts(view["facts"], query, limit * FACT_SHARE, MAX_FACTS))

    hidden = "\n".join(f"- {name} → {now}" for name, now in partly_known(view["story"]["characters"], view["turns"]))

    def build() -> str:
        return "\n\n".join(filter(None, [
            _block("展開", _plot(view)),
            _block("名前がすべては分かっていない人物", hidden),
            _block("あらすじ", view["summary"]["text"]),
            _block("覚えていること", facts),
            _block("関係しそうな過去の会話(抜粋)", transcript(found)),
            _block("直近の会話", transcript(recent)),
            f"# 今回の{PLAYER}の発言\n{_said(player)}",
            "この発言に続く場面を書いてください。",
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
