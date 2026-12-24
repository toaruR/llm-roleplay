"""返事を書かせるための指示文の組み立てと、過去の会話の検索。"""

import math
import re
import unicodedata

from .people import partly_known
from .stories import PLAYER

MAX_FACTS = 80
MAX_FOUND = 3
FOUND_CHARS = 700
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
        for key, label in (("personality", "性格・背景"), ("voice", "口調"), ("sample", "台詞の例"),
                           ("goal", "目的"), ("relations", "関係")):
            if person[key]:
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


def transcript(turns: list[dict]) -> str:
    parts = []
    for turn in turns:
        parts.append(f"[ターン{turn['n']}]")
        if turn["player"]:
            parts.append(f"{PLAYER}: {turn['player']}")
        parts.append(turn["reply"])
    return "\n".join(parts)


def _grams(text: str) -> set[str]:
    """2文字ずつの組。助詞などを拾わないよう、ひらがなだけの組は除く。"""
    grams = set()
    for word in re.findall(r"\w+", unicodedata.normalize("NFKC", text).lower()):
        grams.update(word[i:i + 2] for i in range(len(word) - 1))
    return {g for g in grams if not re.fullmatch(r"[ぁ-ゖー]+", g)}


def rank(query: str, texts: list[str]) -> list[tuple[float, int]]:
    """珍しい文字の組が多く一致する順に (点数, 位置) を返す。一致しないものは含めない。"""
    wanted = _grams(query)
    documents = [_grams(text) for text in texts]
    weights = {}
    for gram in wanted:
        hits = sum(gram in d for d in documents)
        weights[gram] = math.log(1 + len(documents) / hits) if hits else 0
    scores = [(sum(weights[g] for g in wanted & d), i) for i, d in enumerate(documents)]
    return sorted((s for s in scores if s[0] > 0), key=lambda s: (-s[0], -s[1]))


def recent_turns(view: dict) -> list[dict]:
    return [t for t in view["turns"] if t["n"] > view["summary"]["through"]]


def _facts(view: dict, query: str) -> list[dict]:
    facts = view["facts"]
    if len(facts) <= MAX_FACTS:
        return facts
    # 関係するもの、手で直したもの、新しいものの順に残す
    order = [i for _, i in rank(query, [f["content"] for f in facts])]
    order += [i for i, f in enumerate(facts) if f["manual"]]
    order += range(len(facts) - 1, -1, -1)
    kept = sorted(list(dict.fromkeys(order))[:MAX_FACTS])
    return [facts[i] for i in kept]


def turn_prompt(view: dict, player: str) -> str:
    """ターンごとに変わる部分。長すぎるときは、検索結果、古い直近の会話の順に減らす。"""
    recent = recent_turns(view)
    old = [t for t in view["turns"] if t["n"] <= view["summary"]["through"]]
    query = player + "\n" + (recent[-1]["reply"] if recent else "")
    # 今の発言を主に、直前の返事は同点を分ける程度に使う
    texts = [t["player"] + "\n" + t["reply"] for t in old]
    scores = dict((i, s) for s, i in rank(player, texts))
    for score, i in rank(query, texts):
        scores[i] = scores.get(i, 0) + score * 0.2
    best = sorted(scores, key=lambda i: (-scores[i], -i))[:MAX_FOUND]
    found = [{**old[i], "reply": old[i]["reply"][:FOUND_CHARS]} for i in sorted(best)]
    facts = "\n".join(
        f"- (ターン{f['source']}) {f['content']} [知っている人物: {'、'.join(f['knowers']) or 'なし'}]"
        for f in _facts(view, query))

    hidden = "\n".join(f"- {name} → {now}" for name, now in partly_known(view["story"]["characters"], view["turns"]))

    def build() -> str:
        return "\n\n".join(filter(None, [
            _block("展開", _plot(view)),
            _block("名前がすべては分かっていない人物", hidden),
            _block("あらすじ", view["summary"]["text"]),
            _block("覚えていること", facts),
            _block("関係しそうな過去の会話(抜粋)", transcript(found)),
            _block("直近の会話", transcript(recent)),
            f"# 今回の{PLAYER}の発言\n{player}",
            "この発言に続く場面を書いてください。",
        ]))

    text = build()
    while len(text) > PROMPT_CHARS and (found or len(recent) > 2):
        (found or recent).pop(0)
        text = build()
    return text
