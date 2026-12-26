import http.client
import json
import re
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from roleplay import devices, images, instructions, memory, people, prompt, stories
from roleplay.llm import Claude, LLMError, LMStudio, Switch
from roleplay.server import App, make_server
from roleplay.store import Conflict, NotFound, Store

STORY = {
    "title": "雪の山小屋", "world": "吹雪", "opening": "暖炉の火が揺れる。", "player_role": "旅人", "mode": "must",
    "plot": ["停電する", "扉が叩かれる", "客が消える"],
    "characters": [
        {"name": "ミオ", "voice": "短く話す", "secrets": ["ミオは合鍵を隠している"]},
        {"name": "ガク", "voice": "語尾に、でさあ"}],
    "rules": [{"target": "ミオ", "kind": "語り方の決まり", "text": "笑わない"}, {"target": "?", "kind": "?", "text": "魔法は無い"}],
}
EMPTY = {"facts": [], "changed": [], "learned": [], "beats": []}


class FakeLLM:

    def __init__(self):
        self.prompts, self.answers, self.error, self.hook = [], [], None, None

    size = None

    def room(self, system):
        return self.size

    def stream(self, system, text, on_text):
        self.prompts.append((system, text))
        if self.hook:
            self.hook()
        if self.error:
            raise self.error
        on_text("返")
        on_text("事")
        return f"返事{len(self.prompts)}"

    def ask_json(self, system, text, schema):
        self.prompts.append((system, text))
        if self.hook:
            self.hook()
        if self.error:
            raise self.error
        return self.answers.pop(0) if self.answers else (
            {"summary": "要約"} if "summary" in schema["properties"] else EMPTY)


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store, self.llm = Store(Path(folder.name) / "t.sqlite3"), FakeLLM()
        self.story = self.store.save_story(stories.clean_story(STORY))
        self.profile = self.store.save_profile(stories.clean_profile({"label": "控えめ版", "name": "リン"}))
        self.id = self.store.start(self.profile, self.story)

    def play(self, *messages, id=None):
        id = id or self.id
        for message in messages:
            view = self.store.view(id)
            self.store.add_turn(id, view["last"] + 1, view["epoch"], message, f"{message}への返事")

    def remember(self, through, facts=(), changed=(), learned=None, beats=()):
        facts = [(content, knowers, through, terms) for content, knowers, *terms in facts]
        self.store.remember(self.id, self.store.view(self.id)["epoch"], through, facts, changed, learned or {}, beats)

    def contents(self, at=None):
        return [f["content"] for f in self.store.view(self.id, at)["facts"]]

    def fact(self, content):
        return next(f for f in self.store.view(self.id)["facts"] if f["content"] == content)


class StoreTest(Base):
    def test_start_copies_settings_and_secrets(self):
        self.store.save_story(stories.clean_story({**STORY, "title": "変更後"}), self.story)
        self.store.save_profile(stories.clean_profile({"label": "x", "name": "別名"}), self.profile)
        view = self.store.view(self.id)
        self.assertEqual((view["story"]["title"], view["profile"]["name"]), ("雪の山小屋", "リン"))
        self.assertEqual(view["facts"][0]["knowers"], ["ミオ"])
        self.assertEqual(view["turns"], [{"n": 0, "player": "", "reply": "暖炉の火が揺れる。"}])

    def test_rewind_restores_memory_at_that_turn(self):
        self.play("1", "2", "3")
        self.remember(2, [("鍵は机の上", ["ミオ"]), ("雪が降る", ["ガク"])], beats=[0])
        self.play("4", "5")
        self.remember(5, [("鍵は鞄の中", ["ミオ"])], changed=[self.fact("鍵は机の上")["id"]],
                      learned={self.fact("雪が降る")["id"]: ["ミオ"]}, beats=[1])
        self.assertEqual(self.fact("雪が降る")["knowers"], ["ガク", "ミオ"])
        self.assertNotIn("鍵は机の上", self.contents())
        before = self.store.view(self.id, 4)
        self.store.rewind(self.id, 4)
        after = self.store.view(self.id)
        for key in ("turns", "facts", "beats", "remembered", "summary"):
            self.assertEqual(before[key], after[key], key)
        self.assertEqual(self.fact("雪が降る")["knowers"], ["ガク"])
        self.assertIn("鍵は机の上", self.contents())
        self.assertEqual((after["beats"], after["remembered"]), ([0], 2))
        self.store.rewind(self.id, 0)
        self.assertEqual(self.contents(), ["ミオは合鍵を隠している"])

    def test_manual_edits_follow_rewind_and_survive_ai(self):
        self.play("1")
        self.remember(1, [("鍵は赤い", [])])
        self.play("2")
        self.store.edit_fact(self.id, self.fact("鍵は赤い")["id"], "鍵は青い", ["ガク"])
        self.play("3")
        blue = self.fact("鍵は青い")["id"]
        self.remember(3, changed=[blue])
        self.assertIn("鍵は青い", self.contents())
        self.remember(3, learned={blue: ["ミオ"]})
        self.assertEqual((self.fact("鍵は青い")["knowers"], self.fact("鍵は青い")["manual"]), (["ガク", "ミオ"], 1))
        self.store.edit_fact(self.id, self.fact("鍵は青い")["id"], None, [])
        self.assertNotIn("鍵は青い", self.contents())
        self.store.rewind(self.id, 2)
        self.assertEqual(self.fact("鍵は青い")["knowers"], ["ガク"])
        self.store.rewind(self.id, 1)
        self.assertIn("鍵は赤い", self.contents())
        self.assertNotIn("鍵は青い", self.contents())

    def test_summary_versions_follow_rewind(self):
        self.play(*"12345678")
        none = self.store.view(self.id)["summary"]
        self.store.summarize(self.id, 0, "古い", 3, none)
        self.store.edit_summary(self.id, "手直し")
        edited = self.store.view(self.id)["summary"]
        self.assertEqual(edited, {"text": "手直し", "through": 3, "turn": 8})
        with self.assertRaises(Conflict):
            self.store.summarize(self.id, 0, "上書き", 5, none)
        self.store.summarize(self.id, 0, "手直しを含む", 5, edited)
        self.store.rewind(self.id, 6)  # 8ターン目の手直しは、それを含む要約ごと消える
        self.assertEqual(self.store.view(self.id)["summary"]["text"], "古い")
        self.store.rewind(self.id, 2)
        self.assertEqual(self.store.view(self.id)["summary"]["through"], -1)

    def test_old_work_cannot_write_after_rewind(self):
        self.play("1", "2")
        epoch = self.store.view(self.id)["epoch"]
        self.store.rewind(self.id, 1)
        with self.assertRaises(Conflict):
            self.store.remember(self.id, epoch, 2, [("消えた話", [])], [], {}, [])
        with self.assertRaises(Conflict):
            self.store.add_turn(self.id, 2, epoch, "x", "y")

    def test_sessions_are_separate_and_deletes_cascade(self):
        other_profile = self.store.save_profile(stories.clean_profile({"label": "別"}))
        other = self.store.start(other_profile, self.story)
        self.play("秘密の約束")
        self.remember(1, [("約束した", [])])
        self.assertEqual(len(self.store.view(other)["turns"]), 1)
        self.assertNotIn("約束した", [f["content"] for f in self.store.view(other)["facts"]])
        self.assertEqual(self.store.stories()[0]["sessions"], 2)
        self.store.delete_story(self.story)
        self.play("続き")
        self.assertIsNone(self.store.sessions(self.profile)[0]["story_id"])
        self.store.delete_profile(self.profile)
        with self.assertRaises(NotFound):
            self.store.view(self.id)
        with self.store._open() as db:
            rows = [db.execute(f"SELECT count(*) FROM {t} WHERE session_id = ?", (self.id,)).fetchone()[0]
                    for t in ("turns", "facts", "memory_runs")]
        self.assertEqual(rows, [0, 0, 0])
        self.store.view(other)


    def test_opens_data_from_the_first_version(self):
        self.play("1")
        self.remember(1, [("古い事実", ["プレーヤー"])])
        with self.store._open() as db:
            db.execute("ALTER TABLE facts DROP COLUMN source")
            db.execute("ALTER TABLE facts DROP COLUMN terms")
        self.store = Store(self.store.path)
        self.assertEqual((self.fact("古い事実")["source"], self.fact("古い事実")["terms"]), (1, []))
        self.assertEqual(len(self.store.facts_by(self.id, 1)), 2)


class PromptTest(Base):
    def test_voice_and_length_of_narrator_and_people(self):
        view = self.store.view(self.id)
        self.assertNotIn("書き方", prompt.turn_prompt(view, "やあ"))
        people = [{"name": "ミオ", "length": "ひと言だけ"}, {"name": "ガク", "alias": "大男", "length": "3文"}, {"name": "ソラ"}]
        view["story"] = stories.clean_story({**STORY, "narrator_voice": "講談調", "narrator_length": "300字", "characters": people})
        text = prompt.turn_prompt(view, "やあ")
        self.assertIn("# 今回の返事の書き方(必ず守る)\n- 地の文の口調: 講談調\n- 地の文の量(返事全体の合計): 300字\n"
                      "- ミオの台詞の量: ひと言だけ\n- 大男の台詞の量: 3文\n\n# 展開の速さ", text)
        for key in ("narrator_voice", "narrator_length"):  # 前の版で始めたセッション
            del view["story"][key]
        self.assertNotIn("地の文の", prompt.turn_prompt(view, "やあ"))

    def test_running_session_follows_only_voice_and_length(self):
        def edit(**change):
            story = self.store.stories()[0]
            for person, extra in zip(story["characters"], change.pop("people", [])):
                person.update(extra)
            self.store.save_story(stories.clean_story({**story, **change}), self.story)
            return self.store.view(self.id)["story"]

        before = self.store.view(self.id)["story"]
        after = edit(world="砂漠", narrator_voice="講談調", people=[{"name": "ミオン", "length": "ひと言", "voice": "変えた"}])
        expected = json.loads(json.dumps(before))
        expected["narrator_voice"], expected["characters"][0]["length"] = "講談調", "ひと言"
        self.assertEqual(after, expected)
        self.assertEqual(edit(narrator_voice="", people=[{"length": ""}]), before)
        edit(narrator_voice="講談調", characters=[])
        self.store.delete_story(self.story)
        self.assertEqual(self.store.view(self.id)["story"], before)

    def test_extras_are_chosen_per_story_and_reach_running_sessions(self):
        self.assertEqual(stories.clean_story({**STORY, "extras": "x"})["extras"], "none")
        self.assertIn("新しく出して話させ", prompt.turn_prompt(self.store.view(self.id), "やあ"))
        self.store.save_story(stories.clean_story({**STORY, "extras": "allow"}), self.story)
        view = self.store.view(self.id)
        self.assertIn("脇役を出してよい", prompt.turn_prompt(view, "やあ"))
        self.assertNotIn("モブ", prompt.turn_prompt(view, "なぜ?", ask=True))
        del view["story"]["extras"]  # 前の版で始めたセッション
        self.assertIn("新しく出して話させ", prompt.turn_prompt(view, "やあ"))

    def test_pace_is_chosen_per_story_and_reaches_running_sessions(self):
        self.assertEqual(stories.clean_story({**STORY, "pace": "x"})["pace"], "normal")
        for pace, part, gap in (("slow", "少しだけ進める", "3〜6"), ("normal", "状況を1つ", "2〜4"), ("fast", "どんどん進める", "1〜2")):
            self.store.save_story(stories.clean_story({**STORY, "pace": pace}), self.story)
            view = self.store.view(self.id)
            text = prompt.turn_prompt(view, "やあ")
            self.assertIn(part, text)
            self.assertIn(f"{gap} ターンほど空け", text)
        # どこまで進めるかを、注文、展開の指示、質問のほうで決めるとき
        for text in (prompt.turn_prompt(view, "やあ", before="前", order="短く"), prompt.turn_prompt(view, "【展開：雪がやむ】"),
                     prompt.turn_prompt(view, "なぜ?", ask=True)):
            self.assertNotIn("展開の速さ", text)
        del view["story"]["pace"]  # 前の版で始めたセッション
        self.assertIn("状況を1つ", prompt.turn_prompt(view, "やあ"))

    def test_contains_settings_knowledge_and_plot_state(self):
        self.play("鍵を置く")
        self.remember(1, [("リンは鍵を置いた", ["プレーヤー", "ガク"])], beats=[0])
        view = self.store.view(self.id)
        system, text = prompt.system_prompt(view), prompt.turn_prompt(view, "寝る")
        for part in ("旅人", "リン", "[ミオ / 語り方の決まり] 笑わない", "[物語全体 / 世界のルール] 魔法は無い"):
            self.assertIn(part, system)
        self.assertNotIn("控えめ版", system + text)
        for part in ("[済み] 停電する", "[まだ] 扉が叩かれる", "リンは鍵を置いた [知っている人物: プレーヤー、ガク]",
                     "ミオは合鍵を隠している [知っている人物: ミオ]", "鍵を置くへの返事", "寝る"):
            self.assertIn(part, text)

    def test_seed_mode_hides_plot(self):
        id = self.store.start(self.profile, self.store.save_story(stories.clean_story({**STORY, "mode": "seed"})))
        self.assertNotIn("停電", prompt.turn_prompt(self.store.view(id), "x"))

    def test_finds_old_turns_behind_the_summary(self):
        self.play("赤い鍵を井戸に落とした", *[f"雑談{i}をする" for i in range(12)])
        self.store.summarize(self.id, 0, "いろいろあった", 9, self.store.view(self.id)["summary"])
        text = prompt.turn_prompt(self.store.view(self.id), "井戸のことを聞く")
        self.assertIn("赤い鍵を井戸に落とした", text.split("# 直近の会話")[0])
        self.assertNotIn("雑談5をする", text.split("# 直近の会話")[1])

    def test_dropped_turns_are_searched(self):
        self.play("鍵" * 3000, *["長話" * 2000 for _ in range(14)])
        self.remember(3, [("大事な事実", [])])
        self.store.summarize(self.id, 0, "要約", 1, self.store.view(self.id)["summary"])
        text = prompt.turn_prompt(self.store.view(self.id), "鍵鍵の話")
        self.assertLess(len(text), prompt.PROMPT_CHARS)
        self.assertIn("大事な事実", text)
        self.assertIn("鍵鍵", text.split("# 直近の会話")[0])
        self.assertIn("[ターン15]", text)

    def test_small_room_keeps_recent_and_finds_the_rest(self):
        self.play("赤い鍵を井戸に落とした", *["長" * 300 for _ in range(12)])
        self.remember(13, [(f"どうでもよい出来事その{i}", []) for i in range(70)])
        view = self.store.view(self.id)  # あらすじはまだない
        text = prompt.turn_prompt(view, "井戸のことを聞く", 5400)
        self.assertLessEqual(len(text), 5400)
        self.assertIn("赤い鍵を井戸に落とした", text.split("# 直近の会話")[0])
        self.assertEqual([f"[ターン{n}]" in text for n in (9, 10, 13)], [False, True, True])

    def test_finds_by_other_words_only_through_facts(self):
        self.play("羅針盤をミオに預ける", *[f"雑談{i}をする" for i in range(12)])
        self.store.summarize(self.id, 0, "いろいろあった", 9, self.store.view(self.id)["summary"])
        ask = lambda: prompt.turn_prompt(self.store.view(self.id), "約束の品はどこ?").split("# 直近の会話")[0]
        self.assertNotIn("羅針盤", ask())
        self.remember(1, [("ミオは羅針盤を預かった", ["ミオ"], "約束の品", "方位磁針")])
        self.assertIn("プレーヤー: 羅針盤をミオに預ける", ask())
        self.assertNotIn("方位磁針", ask())

    def test_rank_prefers_rare_and_short(self):
        self.assertEqual(prompt.rank("井戸の鍵束", ["鍵束" + "長話" * 300, "鍵束を拾う", "雑談", "井戸で鍵束を見た"]), [3, 1, 0])
        self.assertEqual(prompt.rank("井戸", []), [])


class ThoughtTest(Base):
    def test_split(self):
        for text, expected in {
            "手帳を取る。（寒気がした）「これ、誰の?」（怪しい）": ("手帳を取る。\n「これ、誰の?」", "寒気がした / 怪しい", ""),
            "「まさか（笑）」と言う": ("「まさか（笑）」と言う", "", ""),
            "(半角)歩く": ("歩く", "半角", ""),
            "歩く（閉じ忘れ「台詞」": ("歩く", "閉じ忘れ「台詞」", ""),
            "（外（中）外）歩く": ("歩く", "外（中）外", ""),
            "やあ": ("やあ", "", ""), "（）": ("", "", ""),
            "歩く【展開：ミオが「待て」と言う（怒って）】（怖い）": ("歩く", "怖い", "ミオが「待て」と言う（怒って）"),
            "【展開:半角】【展開：閉じ忘れ": ("", "", "半角\n閉じ忘れ"),
            "「【展開：台詞】」【看板】": ("「【展開：台詞】」【看板】", "", ""),
        }.items():
            with self.subTest(text):
                self.assertEqual(prompt.split_player(text), expected)

    def test_thoughts_are_marked_now_and_dropped_later(self):
        self.play("歩く（ミオが怪しい）", "（黙っていよう）")
        text = prompt.turn_prompt(self.store.view(self.id), "（逃げたい）")
        self.assertEqual(text.count("怪しい"), 1)  # 試験用の返事が繰り返した分だけ
        self.assertNotIn("プレーヤー: \n", text)
        self.assertIn("(何も言わず、何もしない)\nプレーヤーの内心(誰にも伝わらない): 逃げたい", text)

    def test_facts_from_thoughts_belong_to_the_player(self):
        self.play("歩く（ミオが怪しい）", "2")
        self.llm.answers = [{**EMPTY, "facts": [{"content": "リンはミオを疑っている", "knowers": ["ミオ", "ガク"], "turn": 1, "thought": True}]}]
        memory.update(self.store, self.llm, self.id)
        self.assertIn("プレーヤーの内心(誰にも伝わらない): ミオが怪しい", self.llm.prompts[0][1])
        self.assertEqual(self.fact("リンはミオを疑っている")["knowers"], ["プレーヤー"])


class MemoryTest(Base):
    def test_extracts_every_interval_and_maps_names(self):
        self.play("1")
        memory.update(self.store, self.llm, self.id)
        self.assertEqual(self.llm.prompts, [])
        self.play("2")
        secret = self.fact("ミオは合鍵を隠している")["id"]
        self.llm.answers = [{"facts": [{"content": "鍵は赤い", "knowers": ["リン", "ガク", "ガク"], "turn": 1}],
                             "changed": [9999], "learned": [{"id": secret, "knowers": ["リン"]}], "beats": [1, 3, 9]}]
        memory.update(self.store, self.llm, self.id)
        self.assertEqual(self.fact("鍵は赤い")["knowers"], ["プレーヤー", "ガク"])
        self.assertEqual((self.fact("鍵は赤い")["turn"], self.fact("鍵は赤い")["source"]), (2, 1))
        self.assertEqual(self.fact("ミオは合鍵を隠している")["knowers"], ["ミオ", "プレーヤー"])
        view = self.store.view(self.id)
        self.assertEqual((view["beats"], view["remembered"]), ([0], 2))  # 3番目は順番待ち

    def test_failure_is_kept_and_retried(self):
        keeper = memory.Keeper(self.store, self.llm)
        keeper._running[self.id] = False
        self.play("1", "2")
        self.llm.error = LLMError("だめ")
        keeper._work(self.id, False)
        self.assertEqual(self.store.view(self.id)["memory_error"], "だめ")
        self.assertFalse(keeper.busy(self.id))
        self.llm.error = None
        self.play(*[str(i) for i in range(3, 16)])
        memory.update(self.store, self.llm, self.id)
        view = self.store.view(self.id)
        self.assertEqual((view["remembered"], view["memory_error"]), (15, ""))
        self.assertEqual(len(self.llm.prompts), 3)  # 失敗1回 + 10ターンと残り

    def test_summarizes_only_old_and_extracted_turns(self):
        self.play(*["長" * 600 for _ in range(12)])
        memory.update(self.store, self.llm, self.id)
        view = self.store.view(self.id)
        self.assertEqual((view["summary"]["text"], view["summary"]["through"]), ("要約", 7))
        self.assertEqual(prompt.recent_turns(view)[0]["n"], 8)
        self.assertEqual(len(self.llm.prompts), 3)

    def test_small_room_reads_in_parts(self):
        self.play(*["長" * 300 for _ in range(12)])
        self.remember(0, [(f"どうでもよい出来事その{i}", []) for i in range(100)])
        self.llm.size = 3000
        memory.update(self.store, self.llm, self.id)
        self.assertLessEqual(max(len(text) for _, text in self.llm.prompts), 3000)
        view = self.store.view(self.id)
        self.assertEqual((view["remembered"], view["summary"]["through"]), (12, 10))

    def test_terms_are_cleaned_and_survive_changes(self):
        self.play("1", "2")
        self.llm.answers = [{**EMPTY, "facts": [{"content": "ミオは羅針盤を持つ", "knowers": ["ミオ"], "turn": 1,
                                                 "terms": ["羅針盤", " 約束の品 ", "約束の品", ""]}]}]
        memory.update(self.store, self.llm, self.id)
        fact = self.fact("ミオは羅針盤を持つ")
        self.assertEqual(fact["terms"], ["約束の品"])
        self.remember(2, learned={fact["id"]: ["ガク"]})
        fact = self.fact("ミオは羅針盤を持つ")
        self.assertEqual((fact["knowers"], fact["terms"]), (["ミオ", "ガク"], ["約束の品"]))
        self.store.edit_fact(self.id, fact["id"], "ミオは羅針盤を持つ", ["ミオ"])
        self.assertEqual(self.fact("ミオは羅針盤を持つ")["terms"], ["約束の品"])

    def test_rewind_during_update_discards_result(self):
        self.play("1", "2", "3")
        self.llm.hook = lambda: self.store.rewind(self.id, 1)
        self.llm.answers = [{**EMPTY, "facts": [{"content": "消えた話", "knowers": [], "turn": 2}]}]
        with self.assertRaises(Conflict):
            memory.update(self.store, self.llm, self.id)
        self.assertNotIn("消えた話", self.contents())


class HeartTest(Base):
    def shift(self, subject, state, turn=1, reason="真実を知った"):
        return {"subject": subject, "state": state, "reason": reason, "turn": turn}

    def update(self, *shifts):
        self.llm.answers = [{**EMPTY, "shifts": list(shifts)}]
        memory.update(self.store, self.llm, self.id, force=True)

    def now(self, at=None):
        return {k: s["text"] for k, s in prompt.states_now(self.store.view(self.id, at)).items()}

    def test_changes_are_recorded_and_used_in_the_reply(self):
        self.assertNotIn("心境と世の中の今", prompt.turn_prompt(self.store.view(self.id), "x"))
        self.play("1", "2")
        self.update(self.shift("ミオ", "リンを信じている"), self.shift("世の中", "村は教会を疑う", 9),
                    self.shift("リン", "主人公"), self.shift("知らない人", "x"), self.shift("ガク", " "))
        self.assertEqual(self.now(), {"ミオ": "リンを信じている", "": "村は教会を疑う"})
        text = prompt.turn_prompt(self.store.view(self.id), "x")
        self.assertIn("# 心境と世の中の今(設定より優先)\n## 世の中\n- 今: 村は教会を疑う(ターン2から)\n"
                      "## ミオ\n- 今: リンを信じている(ターン1から)\n\n# 展開の速さ", text)
        self.play("3")
        self.update(self.shift("ミオ", "リンを信じている", 3))  # 同じ内容なら加えない
        self.assertIn("- 今: リンを信じている", self.llm.prompts[-1][1])
        self.assertEqual(len(self.store.view(self.id)["states"]), 2)

    def test_rewind_brings_back_the_old_heart(self):
        self.play("1")
        self.update(self.shift("ミオ", "憎い"))
        self.play("2")
        self.update(self.shift("ミオ", "悔いている", 2))
        self.assertEqual((self.now(), self.now(1)), ({"ミオ": "悔いている"}, {"ミオ": "憎い"}))
        self.store.rewind(self.id, 1)
        self.assertEqual(self.now(), {"ミオ": "憎い"})
        self.store.rewind(self.id, 0)
        self.assertEqual(self.now(), {})

    def test_manual_edit_wins_over_running_update(self):
        self.play("1")
        self.llm.hook = lambda: self.store.edit_state(self.id, "ミオ", "手で直した")
        self.update(self.shift("ミオ", "AI の案"))
        self.assertEqual(self.now(), {"ミオ": "手で直した"})
        self.llm.hook = None
        self.play("2")
        self.update(self.shift("ミオ", "その後の変化", 2))
        self.assertEqual(self.now(), {"ミオ": "その後の変化"})
        self.store.edit_state(self.id, "ミオ", "")
        self.assertEqual(self.now(), {})

    def test_triggers_are_given_to_reply_and_memory(self):
        people = [{"name": "ミオ", "alias": "若い女", "relations": "リンを憎む", "arc": "恩人と知れば悔いる"}, {"name": "ガク"}]
        story = stories.clean_story({**STORY, "rules": [], "characters": people, "world_arc": "神託が嘘なら荒れる"})
        self.id = self.store.start(self.profile, self.store.save_story(story))
        text = prompt.turn_prompt(self.store.view(self.id), "x")
        self.assertIn("## 世の中\n- 今: 設定のまま\n- 変わるきっかけ: 神託が嘘なら荒れる\n"
                      "## 若い女\n- 今: 設定のまま\n- 変わるきっかけ: 恩人と知れば悔いる\n\n", text)
        self.play("1")
        self.update(self.shift("若い女", "悔いている"))
        self.assertEqual(self.now(), {"ミオ": "悔いている"})
        self.assertIn("## ミオ\n- 元の関係: リンを憎む\n- 変わるきっかけ: 恩人と知れば悔いる\n- 今: 元のまま", self.llm.prompts[-1][1])


class StoryTest(unittest.TestCase):
    def test_invalid_input_is_refused(self):
        for bad in ({"title": ""}, {"opening": " "}, {"characters": [{"name": ""}]}, {"characters": ["x"]},
                    {"characters": [{"name": "ミオ"}, {"name": "ミオ"}]}, {"characters": [{"name": "プレーヤー"}]},
                    {"title": 3}, {"plot": "x"}, {"world": "あ" * 9000}):
            with self.subTest(bad), self.assertRaises(stories.Invalid):
                stories.clean_story({**STORY, **bad})


class PeopleTest(Base):
    PEOPLE = [{"name": "久住 冬彦", "alias": "小屋番の男"}, {"name": "篠原 灯", "alias": "若い女"}, {"name": "瀬尾 慎吾"}]

    def found(self, text, characters=PEOPLE):
        forms = [f for f in people.names(characters) if f["pattern"]]
        return [m[0] for m in re.finditer("|".join(f["pattern"] for f in forms), text)]

    def test_finds_parts_of_names_but_not_other_words(self):
        self.assertEqual(self.found("久住と瀬尾 慎吾、篠原灯、冬彦さん。小屋番の男が灯りを"),
                         ["久住", "瀬尾 慎吾", "篠原灯", "冬彦", "小屋番の男"])
        self.assertEqual(self.found("久住山、足がガクガク", [*self.PEOPLE, {"name": "ガク"}]), [])
        brothers = [{"name": "久住 冬彦"}, {"name": "久住 春彦"}]
        self.assertEqual(self.found("久住と冬彦と春彦", brothers), ["冬彦", "春彦"])

    def test_name_is_hidden_until_it_appears(self):
        turns = [{"n": 0, "player": "", "reply": "小屋番の男が薪をくべる。"},
                 {"n": 1, "player": "久住さん?", "reply": "小屋番の男「……茶でも飲むか」"},
                 {"n": 2, "player": "", "reply": "小屋番の男「久住だ」\n久住「寝ろ」"}]
        facts = [{"source": 1, "content": "久住 冬彦は篠原 灯に茶を出した", "knowers": ["プレーヤー"]}]
        before, after = (people.known(0, self.PEOPLE, turns[:n], facts) for n in (2, 3))
        self.assertEqual((before["name"], after["name"]), ("小屋番の男", "久住"))
        self.assertEqual(before["facts"][0]["text"], "小屋番の男は若い女に茶を出した")
        self.assertEqual(after["facts"][0]["text"], "久住は若い女に茶を出した")
        self.assertEqual(before["first"]["n"], 0)
        self.assertEqual([s["text"] for s in after["speech"]], ["「……茶でも飲むか」", "「久住だ」", "「寝ろ」"])
        self.assertEqual(people.partly_known(self.PEOPLE, turns[:2]), [("久住 冬彦", "小屋番の男"), ("篠原 灯", "若い女")])
        self.assertEqual(people.partly_known(self.PEOPLE, turns), [("久住 冬彦", "久住"), ("篠原 灯", "若い女")])
        for full in ("久住 冬彦だ", "久住冬彦だ"):
            self.assertEqual(people.partly_known(self.PEOPLE[:1], [{"reply": full}]), [])
        self.assertEqual(people.partly_known([{"name": "ミオ", "alias": "女"}], [{"reply": "ミオ「やあ」"}]), [])

    def test_prompt_and_memory_use_the_alias(self):
        story = stories.clean_story({**STORY, "rules": [], "characters": self.PEOPLE})
        self.id = self.store.start(self.profile, self.store.save_story(story))
        self.assertIn("- 久住 冬彦 → 小屋番の男", prompt.turn_prompt(self.store.view(self.id), "x"))
        self.store.add_turn(self.id, 1, 0, "x", "小屋番の男「久住だ」")
        text = prompt.turn_prompt(self.store.view(self.id), "x")
        self.assertIn("- 久住 冬彦 → 久住\n", text)
        self.assertIn("- 篠原 灯 → 若い女", text)
        self.llm.answers = [{**EMPTY, "facts": [{"content": "名乗った", "knowers": ["小屋番の男", "瀬尾"], "turn": 1}]}]
        memory.update(self.store, self.llm, self.id, force=True)
        self.assertEqual(self.fact("名乗った")["knowers"], ["久住 冬彦", "瀬尾 慎吾"])
        self.assertIn("「小屋番の男」は久住 冬彦のこと", self.llm.prompts[-1][1])


class ReviseTest(unittest.TestCase):
    def setUp(self):
        self.llm, self.story = FakeLLM(), stories.clean_story(STORY)

    def revise(self, answer, **options):
        self.llm.answers = [{"note": "直した", **answer}]
        return stories.revise(self.llm, self.story, "注文", **options)["story"]

    def whole(self, **answer):
        return self.revise({"fields": {}, "characters": [], "add": [], "remove": [], **answer})

    def test_whole_changes_only_what_was_returned(self):
        self.assertEqual(self.whole(), self.story)
        after = self.whole(fields={"world": "南の島"}, characters=[{"number": 1, "name": "ミオル", "voice": "俺"}])
        self.assertEqual((after["world"], after["opening"], after["plot"]),
                         ("南の島", self.story["opening"], self.story["plot"]))
        self.assertEqual(after["characters"][0], {**self.story["characters"][0], "name": "ミオル", "voice": "俺"})
        self.assertEqual(after["characters"][1], self.story["characters"][1])
        self.assertEqual(after["rules"][0]["target"], "ミオル")

    def test_whole_adds_and_removes_people_with_their_rules(self):
        after = self.whole(remove=[1], add=[{"name": "ソウジ", "secrets": []}])
        self.assertEqual([p["name"] for p in after["characters"]], ["ガク", "ソウジ"])
        self.assertEqual([r["text"] for r in after["rules"]], ["魔法は無い"])

    def test_one_person_cannot_change_anything_else(self):
        after = self.revise({"change": {"voice": "老獪", "name": "別人", "world": "x"}}, number=2)
        self.assertEqual(after["characters"][1], {**self.story["characters"][1], "voice": "老獪"})
        self.assertEqual({**after, "characters": 0}, {**self.story, "characters": 0})
        self.assertEqual(after["characters"][0], self.story["characters"][0])
        self.assertIn("2: ガク", self.llm.prompts[-1][1])

    def test_bad_target_and_unusable_answer(self):
        for number in (0, 3):
            with self.assertRaises(stories.Invalid):
                stories.revise(self.llm, STORY, "注文", number)
        self.assertEqual(self.llm.prompts, [])
        with self.assertRaises(LLMError):
            self.whole(characters=[{"number": 1, "name": "ガク"}])


PNG = b"\x89PNG\r\n\x1a\n"


class FakePainter:
    label = note = "試験"
    edits = True

    def __init__(self):
        self.calls, self.error = [], None

    def paint(self, text, base):
        self.calls.append((text, base and base.read_bytes()))
        if self.error:
            raise self.error
        return PNG + str(len(self.calls)).encode()


class ImageTest(Base):
    def setUp(self):
        super().setUp()
        self.painter = FakePainter()
        self.app = App(self.store, self.llm)
        self.app.painters.current = lambda: self.painter
        self.data = self.store.stories()[0]
        self.mio, self.gaku = (p["key"] for p in self.data["characters"])

    def paint(self, subject="", order="", edit=True):
        return self.app.paint(self.story, stories.clean_story(self.data), subject, order, edit)

    def files(self):
        return sorted(p.read_bytes() for p in self.store.pictures.iterdir())

    def test_remake_keeps_old_ones_and_can_go_back(self):
        self.paint()
        self.paint(order="もっと暗く")
        first, second = self.store.images(self.story)
        self.assertEqual([(i["chosen"], i["note"]) for i in (first, second)], [(0, ""), (1, "もっと暗く")])
        self.assertEqual([base for _, base in self.painter.calls], [None, PNG + b"1"])
        self.store.choose_image(first["id"])
        self.assertEqual(self.store.session_images(self.id)["cover"], first["id"])
        self.store.delete_image(first["id"])
        self.assertEqual(self.store.session_images(self.id)["cover"], second["id"])
        self.assertEqual(self.files(), [PNG + b"2"])
        self.store.delete_story(self.story)
        self.assertEqual((self.files(), self.store.session_images(self.id)["cover"]), ([], None))

    def test_only_what_the_player_may_see_is_sent(self):
        self.llm.answers = [{"look": "白髪の男"}]
        self.assertEqual(self.paint(self.mio)["look"], "白髪の男")
        text = self.painter.calls[0][0]
        self.assertIn("白髪の男", text)
        for hidden in ("ミオ", "合鍵", "吹雪", "停電"):
            self.assertNotIn(hidden, text)
        self.assertNotIn("合鍵", self.llm.prompts[0][1])

    def test_picture_follows_the_person_through_renaming(self):
        self.llm.answers = [{"look": "若い男"}]
        self.paint(self.gaku, order="x")
        self.data["characters"][1]["name"] = "ガクト"
        self.store.save_story(stories.clean_story(self.data), self.story)
        self.assertEqual(self.store.session_images(self.id)["people"], [None, self.store.images(self.story)[0]["id"]])

    def test_old_data_gets_keys_and_is_matched_by_name(self):
        with self.store._open() as db:
            for table, column in (("stories", "data"), ("sessions", "story")):
                data = json.loads(db.execute(f"SELECT {column} FROM {table}").fetchone()[0])
                for person in data["characters"]:
                    del person["key"], person["look"]
                db.execute(f"UPDATE {table} SET {column} = ?", (json.dumps(data),))
        self.store = Store(self.store.path)
        key = self.store.stories()[0]["characters"][1]["key"]
        image = self.store.add_image(self.story, key, PNG, "png", "")
        self.assertEqual(self.store.session_images(self.id)["people"], [None, image])
        prompt.system_prompt(self.store.view(self.id))

    def test_way_without_edit_draws_anew(self):
        self.paint()
        self.painter.edits = False
        self.paint(order="もっと暗く")
        text, base = self.painter.calls[1]
        self.assertIsNone(base)
        self.assertNotIn("添えた絵", text)
        self.assertIn("もっと暗く", text)

    def test_failure_leaves_nothing(self):
        self.painter.error = LLMError("断られた")
        with self.assertRaises(LLMError):
            self.paint()
        self.painter.error = None
        self.assertEqual(self.store.images(self.story), [])
        self.paint()  # 失敗した後も、もう一度作れる
        with self.assertRaises(NotFound):
            self.store.add_image(999, "", PNG, "png", "")
        self.assertEqual(self.files(), [PNG + b"2"])


class InstructionTest(unittest.TestCase):
    def test_every_file_is_used_and_can_be_changed(self):
        code = "".join(p.read_text(encoding="utf-8") for p in Path(instructions.__file__).parent.glob("*.py"))
        for path in instructions.FOLDER.glob("*.md"):
            self.assertTrue(f'"{path.stem}"' in code or f"'{path.stem}'" in code or path.stem in ("plot_guide", "plot_must"), path.name)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(instructions, "FOLDER", Path(folder)):
            path = Path(folder, "a.md")
            path.write_text("{USER}と\n{ORDER}\n{SCENE}", encoding="utf-8")
            self.assertEqual(instructions.instruction("a", ORDER="", SCENE="{USER}{X}"), "プレーヤーと\n{USER}{X}")
            path.write_text("直した", encoding="utf-8")
            self.assertEqual(instructions.instruction("a"), "直した")
            path.write_text("{PLAYER}", encoding="utf-8")
            with self.assertRaisesRegex(LLMError, "a.md .*PLAYER"):
                instructions.instruction("a")
            with self.assertRaisesRegex(LLMError, "b.md"):
                instructions.instruction("b")


class PainterTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def script(self, text):
        path = self.folder / "cli.py"
        path.write_text("import json, os, pathlib, sys\nsys.stdin.reconfigure(encoding='utf-8')\n" + text, encoding="utf-8")
        return path

    def test_codex(self):
        thread = "01a2ab48-08d0-79b2-a1e1-cc81f289a34b"
        made = self.folder / "generated_images" / thread
        script = self.script(f"""
print(json.dumps({{"type": "thread.started", "thread_id": "{thread}"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "cannot"}}}}))
if "赤い丸" in sys.stdin.read():
    folder = pathlib.Path({str(made)!r})
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes({PNG!r} + ("-i" in sys.argv and b"edit" or b"new"))
""")
        start = [sys.executable, str(script), "--json"]
        entry = {"name": "codex", "type": "codex", "command": start, "edit": [*start, "-i", "{base}"]}
        codex = images.Painter(entry)
        with mock.patch.dict("os.environ", {"CODEX_HOME": str(self.folder)}):
            self.assertEqual(codex.paint("赤い丸", None), PNG + b"new")
            self.assertFalse(made.exists())
            self.assertEqual(codex.paint("赤い丸", script), PNG + b"edit")
            with self.assertRaisesRegex(LLMError, "cannot"):
                codex.paint("青い丸", None)
        with self.assertRaisesRegex(ValueError, "--json"):
            images.Painter({**entry, "command": ["codex"]})

    def test_command(self):
        script = str(self.script(f"pathlib.Path(sys.argv[1], 'x.png').write_bytes({PNG!r} + sys.stdin.read().encode()"
                                 " + b''.join(pathlib.Path(p).read_bytes() for p in sys.argv[2:]))"))
        entry = {"name": "手元", "command": [sys.executable, script, "{out}"]}
        command = images.Painter(entry)
        self.assertEqual((command.paint("山", None), command.edits), (PNG + "山".encode(), False))
        base = self.folder / "base.png"
        base.write_bytes(b"old")
        command = images.Painter({**entry, "edit": [*entry["command"], "{base}"]})
        self.assertEqual((command.paint("山", base), command.edits), (PNG + "山".encode() + b"old", True))
        with self.assertRaisesRegex(LLMError, "受け取れません"):
            images.Painter({**entry, "command": [sys.executable, "-c", "pass", "{out}"]}).paint("山", None)
        for wrong in ({"command": ["a"]}, {"command": "a {out}"}, {"edit": ["a", "{out}"]}, {"timeout": 0}, {"name": ""}):
            with self.assertRaises(ValueError):
                images.Painter({**entry, **wrong})

    def test_ways_come_from_the_file(self):
        store = Store(self.folder / "t.sqlite3")
        file = self.folder / "painters.json"
        painters = images.Painters(store, file)
        ids = lambda: [o["id"] for o in painters.state()["options"]]
        self.assertEqual((ids(), painters.state()["error"], painters.current().type), (["codex"], "", "codex"))
        good = {"name": "手元", "command": ["a", "{out}"]}
        text = json.dumps([good, {"name": "誤り", "command": ["a"]}, good, *images.DEFAULT])
        file.write_text(text, encoding="utf-8")
        images.Painters(store, file)
        self.assertEqual(file.read_text(encoding="utf-8"), text)  # 書いた内容を上書きしない
        self.assertEqual(ids(), ["手元", "codex"])  # 起動し直さなくても効く
        self.assertEqual(painters.current().label, "codex")
        self.assertRegex(painters.state()["error"], "誤り.*重複")
        self.assertFalse(painters.choose("誤り"))
        self.assertTrue(painters.choose("手元"))
        self.assertEqual(painters.current().label, "手元")
        file.write_text(json.dumps(images.DEFAULT), encoding="utf-8")
        with self.assertRaisesRegex(LLMError, "手元"):  # 黙って codex に送らない
            painters.current()
        file.write_text("[", encoding="utf-8")
        self.assertEqual(ids(), [])


class FakeStudio(BaseHTTPRequestHandler):
    """LM Studio の代わり。トークンが違えば断る。"""

    def log_message(self, *_):
        pass

    def answer(self, status, body):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        if self.headers.get("Authorization") == "Bearer good":
            return True
        self.answer(401, b"{}")

    def do_GET(self):
        if self.allowed():
            loaded = [{"id": "big:2", "config": {"context_length": self.server.context}}]
            self.answer(200, json.dumps({"models": [
                {"type": "llm", "key": "big", "display_name": "Big", "loaded_instances": loaded},
                {"type": "llm", "key": "cold", "display_name": "Cold", "loaded_instances": []},
                {"type": "embedding", "key": "embed", "loaded_instances": []}]}).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.allowed():
            self.server.requests.append(body)
            events = [{"choices": [{"delta": {"content": part}}]} for part in self.server.parts]
            events.append({"choices": [{"delta": {}, "finish_reason": self.server.finish}]})
            self.answer(200, "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode() + b"data: [DONE]\n\n")


def fake_studio(test):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeStudio)
    server.context, server.parts, server.finish, server.requests = 32000, ["あ", "い"], "stop", []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server, f"http://127.0.0.1:{server.server_address[1]}"


class LMStudioTest(unittest.TestCase):
    def setUp(self):
        self.studio, url = fake_studio(self)
        self.llm = LMStudio(url, "good", "big")

    def test_streams_without_thoughts(self):
        self.studio.parts = ["<thi", "nk>秘密の考え</th", "ink>\n\n夜", "だ"]
        got = []
        self.assertEqual(self.llm.stream("決まり", "発言", got.append), "夜だ")
        self.assertEqual(got, ["夜", "だ"])
        self.assertEqual(self.studio.requests[0]["model"], "big:2")
        self.assertEqual([m["content"] for m in self.studio.requests[0]["messages"]], ["決まり", "発言"])

    def test_json_must_match(self):
        schema = {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}
        self.studio.parts = ['{"summary": ', '"要約"}']
        self.assertEqual(self.llm.ask_json("", "x", schema), {"summary": "要約"})
        self.assertEqual(self.studio.requests[0]["response_format"]["json_schema"]["schema"], schema)
        for parts in (["{}"], ["文章"]):
            self.studio.parts = parts
            with self.assertRaisesRegex(LLMError, "読み取れません"):
                self.llm.ask_json("", "x", schema)

    def test_short_context_is_refused_not_cut(self):
        self.studio.context = 4096
        self.assertLess(self.llm.room("あ" * 1000), 2000)
        with self.assertRaisesRegex(LLMError, "4096"):
            self.llm.stream("あ" * 3000, "x", print)
        self.assertEqual(self.studio.requests, [])

    def test_failures(self):
        self.studio.finish = "length"
        with self.assertRaisesRegex(LLMError, "途中で止まりました"):
            self.llm.stream("", "x", lambda _: None)
        self.studio.finish = None
        with self.assertRaisesRegex(LLMError, "途中で切れました"):
            self.llm.stream("", "x", lambda _: None)
        with self.assertRaisesRegex(LLMError, "トークン"):
            LMStudio(self.llm.url, "bad", "big").models()
        with self.assertRaisesRegex(LLMError, "見つかりません"):
            LMStudio(self.llm.url, "good", "gone").stream("", "x", print)


class ServerTest(Base):
    def setUp(self):
        super().setUp()
        self.app = App(self.store, self.llm)
        self.app.keeper.request = lambda *_, **__: None
        self.server = make_server(self.app, 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
        connection.request(method, path, None if body is None else json.dumps(body), headers)
        response = connection.getresponse()
        text = response.read().decode()
        connection.close()
        return response.status, text

    def turn(self, **body):
        status, text = self.call("POST", f"/api/sessions/{self.id}/turns", body)
        self.assertEqual(status, 200, text)
        return [json.loads(line) for line in text.splitlines()]

    def replies(self):
        return [(t["player"], t["reply"]) for t in self.store.view(self.id)["turns"][1:]]

    def test_turn_streams_and_saves(self):
        self.assertEqual(self.turn(player="やあ"), [{"text": "返"}, {"text": "事"}, {"done": True}])
        self.assertEqual(self.replies(), [("やあ", "返事1")])

    def test_again_with_an_order_shows_the_old_reply(self):
        self.play("渡す")
        self.turn(player="", again=True, order="手紙は手元にない")
        text = self.llm.prompts[-1][1]
        self.assertIn("# 前に書いた返事(作り直す)\n渡すへの返事", text)
        self.assertIn("# 作り直しの注文(必ず守る)\n手紙は手元にない\n\n「作り直しの注文」に合わせて", text)
        self.assertNotIn("続く場面を書いてください", text)
        self.assertEqual(self.replies(), [("渡す", "返事1")])
        self.turn(player="", again=True)
        self.assertNotIn("作り直", self.llm.prompts[-1][1])
        self.turn(player="次", order="無視する")
        self.assertNotIn("無視する", self.llm.prompts[-1][1])
        self.assertEqual(self.call("POST", f"/api/sessions/{self.id}/turns", {"player": "", "again": True, "order": 3})[0], 400)

    def test_lead_is_ordered_now_and_dropped_later(self):
        self.turn(player="歩く【展開：ミオが出て行く】")
        text = self.llm.prompts[-1][1]
        self.assertIn("の発言\n歩く\n", text)
        self.assertIn("# 展開の指示(必ず起こす)\nミオが出て行く\n\n「展開の指示」は", text)
        self.turn(player="", again=True, order="静かに")
        self.assertIn("ミオが出て行く", self.llm.prompts[-1][1])
        self.turn(player="次")
        self.assertNotIn("ミオが出て行く", self.llm.prompts[-1][1])
        self.assertNotIn("展開の指示", self.llm.prompts[-1][1])

    def ask(self, question):
        status, text = self.call("POST", f"/api/sessions/{self.id}/questions", {"question": question})
        self.assertEqual(status, 200, text)
        return [json.loads(line) for line in text.splitlines()]

    def questions(self):
        return [(q["turn"], q["question"], q["answer"]) for q in self.store.view(self.id)["questions"]]

    def test_question_does_not_advance_the_story(self):
        self.play("1", "2")
        self.assertEqual(self.ask("なぜ吹雪?")[-1], {"done": True})
        system, text = self.llm.prompts[-1]
        self.assertIn("今は物語を止めて", system)
        self.assertNotIn("地の文は", system)
        self.assertIn("# 今回の質問\nなぜ吹雪?", text)
        self.assertNotIn("場面を書いてください", text)
        for secret in ("合鍵", "停電する", "短く話す", "笑わない"):  # 指示では守られないので、渡さない
            self.assertNotIn(secret, system + text)
        self.assertIn("魔法は無い", system)
        self.assertEqual(len(self.replies()), 2)
        self.assertEqual(self.questions(), [(2, "なぜ吹雪?", "返事1")])
        self.assertEqual(json.loads(self.call("GET", f"/api/sessions/{self.id}")[1])["questions"][0]["answer"], "返事1")
        # 作り直しでも残り、返事に渡る。そのターンより前へ戻ると消える
        self.turn(again=True)
        self.assertIn("- 問い: なぜ吹雪?\n  答え: 返事1", self.llm.prompts[-1][1])
        self.assertEqual(len(self.questions()), 1)
        self.store.rewind(self.id, 1)
        self.assertEqual(self.questions(), [])

    def test_question_failure_limits_and_delete(self):
        self.llm.error = LLMError("混雑")
        self.assertEqual(self.ask("何?"), [{"error": "混雑"}])
        self.assertEqual(self.questions(), [])
        path = f"/api/sessions/{self.id}/questions"
        for bad in ("", " ", "あ" * 1001, 3):
            self.assertEqual(self.call("POST", path, {"question": bad})[0], 400)
        self.llm.error = None
        self.ask("何?")
        number = self.store.view(self.id)["questions"][0]["id"]
        other = self.store.start(self.profile, self.story)
        self.assertEqual(self.call("DELETE", f"/api/sessions/{other}/questions/{number}")[0], 404)
        self.assertEqual(self.call("DELETE", f"{path}/{number}")[0], 200)
        self.assertEqual(self.questions(), [])

    def test_old_answers_are_dropped_first(self):
        view = self.store.view(self.id)
        view["questions"] = [{"question": f"問{i}", "answer": "あ" * 1400} for i in range(3)]
        text = prompt.turn_prompt(view, "x")
        self.assertNotIn("問0", text)
        self.assertLess(text.index("問1"), text.index("問2"))

    def test_again_replaces_only_on_success(self):
        self.play("1", "2")
        self.remember(2, [("二回目の話", [])])
        self.llm.error = LLMError("混雑")
        self.assertEqual(self.turn(again=True), [{"error": "混雑"}])
        self.assertEqual(self.replies()[1], ("2", "2への返事"))
        self.assertEqual(self.turn(player="新規"), [{"error": "混雑"}])
        self.assertEqual(len(self.replies()), 2)
        self.llm.error = None
        self.turn(again=True)
        self.assertEqual(self.replies()[1], ("2", "返事3"))
        self.assertNotIn("二回目の話", self.llm.prompts[-1][1])
        self.assertNotIn("二回目の話", self.contents())

    def test_overlapping_work_is_refused(self):
        inside = []
        self.llm.hook = lambda: (setattr(self.llm, "hook", None),
                                 inside.append(self.call("POST", f"/api/sessions/{self.id}/rewind", {"to": 0})[0]),
                                 inside.append(self.turn(player="割り込み")))
        self.turn(player="先")
        self.assertEqual(inside[0], 409)
        self.assertIn("error", inside[1][0])
        self.assertEqual([p for p, _ in self.replies()], ["先"])

    def test_management_and_memory_api(self):
        status, text = self.call("POST", "/api/stories", STORY)
        story = json.loads(text)["id"]
        status, text = self.call("POST", f"/api/profiles/{self.profile}/stories/{story}/sessions", {})
        id = json.loads(text)["id"]
        self.assertEqual(self.call("PUT", f"/api/sessions/{id}", {"title": "夜の回"})[0], 200)
        titles = [s["title"] for s in json.loads(self.call("GET", f"/api/profiles/{self.profile}/sessions")[1])]
        self.assertCountEqual(titles, ["1回目", "夜の回"])
        self.assertEqual(self.call("POST", f"/api/sessions/{id}/facts", {"content": "足した", "knowers": ["ガク"]})[0], 200)
        data = json.loads(self.call("GET", f"/api/sessions/{id}/memory")[1])
        self.assertEqual(data["facts"][-1]["content"], "足した")
        self.assertEqual(self.call("DELETE", f"/api/sessions/{id}/facts/{data['facts'][-1]['id']}")[0], 200)
        self.assertEqual(self.call("PUT", f"/api/sessions/{id}/summary", {"text": "書いた"})[0], 200)
        self.assertEqual(self.call("PUT", f"/api/sessions/{id}/states", {"subject": "ガク", "text": "疑う"})[0], 200)
        self.assertEqual(self.call("PUT", f"/api/sessions/{id}/states", {"subject": "誰か", "text": "x"})[0], 400)
        states = json.loads(self.call("GET", f"/api/sessions/{id}/memory")[1])["states"]
        self.assertEqual([(s["label"], len(s["history"])) for s in states], [("世の中", 0), ("ミオ", 0), ("ガク", 1)])
        self.assertEqual(self.call("DELETE", f"/api/sessions/{id}")[0], 200)
        self.assertEqual(self.call("GET", f"/api/sessions/{id}")[0], 404)

    def test_settings_keep_the_connection_and_hide_the_token(self):
        read = lambda: json.loads(self.call("GET", "/api/settings")[1])
        self.assertEqual(read(), {"enter_sends": True})
        self.store.save_settings({"url": "http://x", "token": "secret"})
        self.assertEqual(json.loads(self.call("PUT", "/api/settings", {"enter_sends": False})[1]), {"enter_sends": False})
        self.assertEqual(read(), {"enter_sends": False})
        self.assertEqual(self.store.settings(), {"url": "http://x", "token": "secret", "enter_sends": False})
        self.assertEqual(self.call("PUT", "/api/settings", {"enter_sends": "x"})[0], 400)

    def test_revise_api_does_not_save(self):
        self.llm.answers = [{"change": {"voice": "老獪"}, "note": "直した"}]
        status, text = self.call("POST", "/api/stories/revise", {"story": STORY, "request": "老獪に", "number": 1})
        self.assertEqual((status, json.loads(text)["story"]["characters"][0]["voice"]), (200, "老獪"))
        self.assertEqual(self.store.stories()[0]["characters"][0]["voice"], "短く話す")
        for bad in ({"request": ""}, {"number": "1"}, {"number": True}, {"number": 9}, {"story": None}):
            body = {"story": STORY, "request": "x", "number": 1, **bad}
            self.assertEqual(self.call("POST", "/api/stories/revise", body)[0], 400, bad)

    def person(self, index, at):
        status, text = self.call("GET", f"/api/sessions/{self.id}/people/{index}?at={at}")
        self.assertEqual(status, 200, text)
        return json.loads(text)

    def test_person_shows_only_what_the_player_knew_then(self):
        for n, reply in enumerate(["窓辺にミオが立つ。\nミオ「……誰」\nガク「ミオ「さん」でさあ」", "ミオ 「一」", "ミオ「二」\nミオ『三』"], 1):
            self.store.add_turn(self.id, n, 0, "x", reply)
        secret = self.fact("ミオは合鍵を隠している")["id"]
        self.store.remember(self.id, 0, 3, [("ミオは泳げない", ["プレーヤー"], 2, []), ("ミオはガクが苦手", ["ガク"], 1, []),
                                            ("ガクは商人", ["プレーヤー"], 1, [])], [], {secret: ["プレーヤー"]}, [])
        one, two, three = (self.person(0, n) for n in (1, 2, 3))
        self.assertEqual((one["facts"], one["first"]), ([], {"n": 1, "text": "窓辺にミオが立つ。"}))
        self.assertEqual([s["text"] for s in one["speech"]], ["「……誰」"])
        self.assertEqual(two["facts"], [{"n": 2, "text": "ミオは泳げない"}])
        self.assertEqual([f["text"] for f in three["facts"]], ["ミオは泳げない", "ミオは合鍵を隠している"])
        self.assertEqual([s["text"] for s in three["speech"]], ["「一」", "「二」", "『三』"])
        self.assertEqual(self.person(0, 0)["first"], None)
        self.assertNotIn("短く話す", json.dumps([one, two, three], ensure_ascii=False))
        for path in ("9?at=1", "0?at=4"):
            self.assertEqual(self.call("GET", f"/api/sessions/{self.id}/people/{path}")[0], 404)
        for path in ("0", "0?at=-1", "0?at=x"):
            self.assertEqual(self.call("GET", f"/api/sessions/{self.id}/people/{path}")[0], 400)

    def test_bad_requests(self):
        self.assertEqual(self.call("GET", "/")[0], 200)
        self.assertEqual(self.call("GET", "/../roleplay/llm.py")[0], 404)
        self.assertEqual(self.call("GET", "/api/stories", Host="evil.example")[0], 403)
        self.assertEqual(self.call("POST", "/api/stories", STORY, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.call("POST", "/api/stories", STORY, Content_Type="text/plain")[0], 400)
        self.assertEqual(self.call("POST", f"/api/sessions/{self.id}/turns", {"player": " "})[0], 400)
        self.assertEqual(self.call("POST", f"/api/sessions/{self.id}/rewind", {"to": 0})[0], 409)
        self.assertEqual(self.call("POST", "/api/sessions/999/turns", {"player": "x"})[0], 404)

    def test_switches_llm_and_hides_token(self):
        studio, url = fake_studio(self)
        claude = Claude()
        claude.stream = lambda *_: "claude の返事"
        self.app.llm = Switch(self.store, claude)
        self.assertEqual(self.call("PUT", "/api/llm", {"kind": "lmstudio", "model": "big"})[0], 502)
        for bad in ("ftp://a", "http://a/b", "http://u:p@a", "http://a:x"):
            self.assertEqual(self.call("PUT", "/api/llm/server", {"url": bad})[0], 400, bad)
        self.assertEqual(self.call("PUT", "/api/llm/server", {"url": url, "token": "bad"})[0], 502)
        self.assertEqual(self.store.settings(), {})
        status, text = self.call("PUT", "/api/llm/server", {"url": url + "/v1", "token": "good"})
        self.assertEqual((status, [m["id"] for m in json.loads(text)["models"]]), (200, ["big", "cold"]))
        self.assertNotIn("good", text + self.call("GET", "/api/llm")[1])
        self.assertEqual(self.call("PUT", "/api/llm/server", {"url": url})[0], 200)  # 保存済みのトークンを使う
        other, other_url = fake_studio(self)
        self.assertEqual(self.call("PUT", "/api/llm/server", {"url": other_url})[0], 502)  # 別の相手には渡さない
        self.turn(player="1")
        self.call("PUT", "/api/llm", {"kind": "lmstudio", "model": "big"})
        self.turn(player="2")
        self.assertIn("claude の返事", studio.requests[0]["messages"][1]["content"])
        self.call("PUT", "/api/llm", {"kind": "claude"})
        self.turn(player="3")
        self.assertEqual([r for _, r in self.replies()], ["claude の返事", "あい", "claude の返事"])

    def test_devices_need_permission_on_this_pc(self):
        door = make_server(self.app, 0, lan=True)
        threading.Thread(target=door.serve_forever, daemon=True).start()
        self.addCleanup(door.server_close)
        self.addCleanup(door.shutdown)
        port = door.server_address[1]

        def phone(method, path, body=None, cookie="", **headers):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            headers = {"Content-Type": "application/json", "User-Agent": "x (iPhone; <b>)", "Cookie": cookie, **headers}
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            text = response.read().decode()
            connection.close()
            return response.status, text, response.getheader("Set-Cookie")

        # 許可されるまでは、許可を求める画面しか使えない
        self.assertIn("許可を求める", phone("GET", "/")[1])
        for method, path, body in (("GET", "/app.js", None), ("GET", "/api/profiles", None), ("GET", "/images/1", None),
                                   ("DELETE", f"/api/sessions/{self.id}", None), ("POST", f"/api/sessions/{self.id}/turns", {"player": "x"}),
                                   ("GET", "/api/devices", None), ("PUT", "/api/devices/waiting", {"code": "0000", "allow": True})):
            self.assertEqual(phone(method, path, body, "roleplay_device=x")[0], 401, path)
        self.assertEqual(phone("POST", "/pair", {"x": "a" * 2000})[0], 400)
        self.assertEqual(phone("POST", "/pair", {}, Origin="http://evil.example")[0], 403)
        self.assertEqual(phone("GET", "/", Host=f"evil.example:{port}")[0], 403)

        first = json.loads(phone("POST", "/pair", {})[1])
        mine = json.loads(phone("POST", "/pair", {})[1])  # 求め直すと、前の番号は使えない
        self.assertEqual(json.loads(phone("POST", "/pair/state", {"secret": first["secret"]})[1]), {"state": "gone"})
        self.assertEqual(json.loads(phone("POST", "/pair/state", {"secret": mine["secret"]})[1]), {"state": "waiting"})
        state = json.loads(self.call("GET", "/api/devices")[1])
        self.assertEqual(state["waiting"], [{"code": mine["code"], "name": "iPhone", "ip": "127.0.0.1"}])
        self.assertEqual((state["address"], len(state["qr"])), (f"http://127.0.0.1:{port}/", 29))
        self.assertNotIn(mine["secret"], json.dumps(state))
        self.assertEqual(self.call("PUT", "/api/devices/waiting", {"code": mine["code"], "allow": True})[0], 200)
        _, text, cookie = phone("POST", "/pair/state", {"secret": mine["secret"]})
        self.assertEqual(json.loads(text), {"state": "allowed"})
        self.assertIn("HttpOnly", cookie)
        self.assertEqual(json.loads(phone("POST", "/pair/state", {"secret": mine["secret"]})[1]), {"state": "gone"})  # 目印は一度だけ

        # 許可した後は遊べるが、接続先と機器の管理は PC からだけ
        cookie = cookie.split(";")[0]
        self.assertNotIn(cookie.split("=")[1].encode(), self.store.path.read_bytes())
        self.assertIn("/app.js", phone("GET", "/", cookie=cookie)[1])
        self.assertEqual(json.loads(phone("GET", "/api/place", cookie=cookie)[1])["here"], False)
        self.assertIn('"done": true', phone("POST", f"/api/sessions/{self.id}/turns", {"player": "やあ"}, cookie)[1])
        for method, path, body in (("PUT", "/api/llm/server", {"url": "http://127.0.0.1:1"}), ("GET", "/api/devices", None),
                                   ("PUT", "/api/devices/waiting", {"code": "0000", "allow": True}), ("DELETE", "/api/devices/1", None)):
            self.assertEqual(phone(method, path, body, cookie)[0], 403, path)
        self.assertEqual(phone("GET", "/api/profiles", cookie=cookie, Origin="http://evil.example")[0], 403)
        [device] = json.loads(self.call("GET", "/api/devices")[1])["devices"]
        self.assertEqual(self.call("DELETE", f"/api/devices/{device['id']}")[0], 200)
        self.assertEqual(phone("GET", "/api/profiles", cookie=cookie)[0], 401)

        # 断る、時間切れ
        mine = json.loads(phone("POST", "/pair", {})[1])
        self.assertEqual(self.call("PUT", "/api/devices/waiting", {"code": mine["code"], "allow": False})[0], 200)
        self.assertEqual(json.loads(phone("POST", "/pair/state", {"secret": mine["secret"]})[1]), {"state": "gone"})
        mine = json.loads(phone("POST", "/pair", {})[1])
        with mock.patch("roleplay.devices.time.time", return_value=time.time() + 301):
            self.assertEqual(self.call("PUT", "/api/devices/waiting", {"code": mine["code"], "allow": True})[0], 400)
        for n in range(devices.MAX_WAITING):
            self.app.devices.ask(f"192.168.0.{n}", "")
        self.assertEqual(phone("POST", "/pair", {})[0], 429)

    def test_only_home_addresses_are_opened(self):
        self.assertTrue(all(map(devices.is_home, ("192.168.0.10", "10.1.2.3", "172.16.0.1"))))
        self.assertFalse(any(map(devices.is_home, ("0.0.0.0", "8.8.8.8", "127.0.0.1", "172.32.0.1", "::", "x", ""))))

    def test_images_over_http(self):
        path = f"/api/stories/{self.story}/images/upload?subject="
        def send(data, kind="image/png", path=path):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
            connection.request("POST", path, data, {"Content-Type": kind})
            response = connection.getresponse()
            result = response.status, response.read()
            connection.close()
            return result
        self.assertEqual(send(b"<svg/>")[0], 400)
        self.assertEqual(send(PNG, path=path + "../x")[0], 400)
        self.assertEqual(send(PNG, path="/api/stories/999/images/upload")[0], 404)
        self.assertEqual(send(PNG, "text/plain")[0], 400)
        image = json.loads(send(PNG + b"1" * 2_000_000)[1])["images"][0]["id"]
        self.assertEqual(json.loads(self.call("GET", f"/api/sessions/{self.id}")[1])["images"], {"cover": image, "people": [None, None]})
        self.assertEqual(self.call("GET", "/images/999")[0], 404)
        self.assertNotIn("file", json.loads(self.call("GET", "/api/stories")[1])[0]["images"][0])
        self.assertEqual(self.call("PUT", "/api/painter", {"kind": "x"})[0], 400)
        self.assertEqual(self.call("DELETE", f"/api/images/{image}")[0], 200)


if __name__ == "__main__":
    unittest.main()
