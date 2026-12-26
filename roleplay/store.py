"""SQLite への保存。

記憶は「どのターンの時点で生まれ、どのターンで変わったか」を持つ。
view(at=n) は n ターン目が終わった時点の状態を返し、rewind(n) はそこまで実際に戻す。
事実は数ターン分をまとめて取り出すので、turn はその区切りのターン、source は実際に起きたターンを表す。
"""

import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .stories import new_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS stories (
  id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS profiles (
  id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  story_id INTEGER REFERENCES stories(id) ON DELETE SET NULL,
  title TEXT NOT NULL, story TEXT NOT NULL, profile TEXT NOT NULL,
  epoch INTEGER NOT NULL DEFAULT 0, memory_error TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS turns (
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  n INTEGER NOT NULL, player TEXT NOT NULL, reply TEXT NOT NULL,
  PRIMARY KEY (session_id, n));
CREATE TABLE IF NOT EXISTS facts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  content TEXT NOT NULL, knowers TEXT NOT NULL, manual INTEGER NOT NULL DEFAULT 0,
  turn INTEGER NOT NULL, ended INTEGER, source INTEGER, terms TEXT NOT NULL DEFAULT '[]');
CREATE INDEX IF NOT EXISTS facts_session ON facts(session_id);
CREATE TABLE IF NOT EXISTS summaries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  text TEXT NOT NULL, through INTEGER NOT NULL, turn INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS memory_runs (
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  through INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS beats (
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  beat INTEGER NOT NULL, turn INTEGER NOT NULL, PRIMARY KEY (session_id, beat));
CREATE TABLE IF NOT EXISTS states (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  subject TEXT NOT NULL, text TEXT NOT NULL, reason TEXT NOT NULL,
  manual INTEGER NOT NULL, turn INTEGER NOT NULL, source INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS states_session ON states(session_id);
CREATE TABLE IF NOT EXISTS questions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  turn INTEGER NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS questions_session ON questions(session_id);
CREATE TABLE IF NOT EXISTS images (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  story_id INTEGER NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
  subject TEXT NOT NULL, file TEXT NOT NULL, note TEXT NOT NULL, chosen INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS images_story ON images(story_id);
CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, token TEXT NOT NULL UNIQUE, added_at REAL NOT NULL, seen_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL);
"""


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _with_manner(mine: dict, now: dict | None) -> dict:
    """写し取った設定のうち、語りの口調と文章量、展開の速さ、モブを出すかだけを、物語の今の内容にする。物語が消えていれば写しのまま使う。"""
    if now is None:
        return mine
    by_key = {p["key"]: p for p in now["characters"]}
    by_name = {p["name"]: p for p in now["characters"]}  # 目印ができる前に始めたセッションでは、名前で探す
    people = []
    for person in mine["characters"]:
        same = by_key.get(person["key"]) if "key" in person else by_name.get(person["name"])
        people.append({**person, "length": same.get("length", "")} if same else person)
    return {**mine, **{k: now.get(k, "") for k in ("narrator_voice", "narrator_length")},
            "pace": now.get("pace", "normal"), "extras": now.get("extras", "none"), "characters": people}


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.pictures = self.path.parent / "images"
        with self._open() as db:
            db.execute("PRAGMA journal_mode = WAL")
        with self._open() as db:
            for statement in SCHEMA.split(";"):
                db.execute(statement)
            columns = {r["name"] for r in db.execute("PRAGMA table_info(facts)")}
            for name, kind in (("source", "INTEGER"), ("terms", "TEXT NOT NULL DEFAULT '[]'")):
                if name not in columns:
                    db.execute(f"ALTER TABLE facts ADD COLUMN {name} {kind}")  # 前の版で作ったデータ
            for row in db.execute("SELECT id, data FROM stories").fetchall():
                data = json.loads(row["data"])
                if any("key" not in p for p in data["characters"]):
                    for person in data["characters"]:
                        person.setdefault("key", new_key())
                    db.execute("UPDATE stories SET data = ? WHERE id = ?", (_dump(data), row["id"]))

    @contextmanager
    def _open(self, write: bool = False):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    # 絵

    def images(self, story_id: int) -> list[dict]:
        """物語の絵。subject は人物の key で、表紙なら空。chosen は、画面に出す1枚。"""
        with self._open() as db:
            return [dict(r) for r in db.execute(
                "SELECT id, subject, file, note, chosen FROM images WHERE story_id = ? ORDER BY id", (story_id,))]

    def picture(self, id: int) -> Path:
        with self._open() as db:
            row = db.execute("SELECT file FROM images WHERE id = ?", (id,)).fetchone()
        if not row or not (self.pictures / row["file"]).is_file():
            raise NotFound
        return self.pictures / row["file"]

    def add_image(self, story_id: int, subject: str, data: bytes, kind: str, note: str) -> int:
        """絵を加えて、画面に出す1枚にする。前の絵は残す。"""
        self.pictures.mkdir(exist_ok=True)
        file = f"{secrets.token_hex(16)}.{kind}"
        (self.pictures / file).write_bytes(data)
        try:
            with self._open(write=True) as db:
                if not db.execute("SELECT 1 FROM stories WHERE id = ?", (story_id,)).fetchone():
                    raise NotFound
                db.execute("UPDATE images SET chosen = 0 WHERE story_id = ? AND subject = ?", (story_id, subject))
                return db.execute("INSERT INTO images (story_id, subject, file, note, chosen) VALUES (?,?,?,?,1)",
                                  (story_id, subject, file, note)).lastrowid
        except BaseException:
            self._remove([file])
            raise

    def choose_image(self, id: int) -> None:
        with self._open(write=True) as db:
            row = db.execute("SELECT story_id, subject FROM images WHERE id = ?", (id,)).fetchone()
            if not row:
                raise NotFound
            db.execute("UPDATE images SET chosen = (id = ?) WHERE story_id = ? AND subject = ?",
                       (id, row["story_id"], row["subject"]))

    def delete_image(self, id: int) -> None:
        """出している絵を消したら、残りの中で一番新しいものを出す。"""
        with self._open(write=True) as db:
            row = db.execute("SELECT * FROM images WHERE id = ?", (id,)).fetchone()
            if not row:
                raise NotFound
            db.execute("DELETE FROM images WHERE id = ?", (id,))
            if row["chosen"]:
                db.execute("UPDATE images SET chosen = 1 WHERE id = (SELECT max(id) FROM images "
                           "WHERE story_id = ? AND subject = ?)", (row["story_id"], row["subject"]))
        self._remove([row["file"]])

    def session_images(self, id: int) -> dict:
        """セッションで出す絵の id。物語の側で後から付けた絵も出す。"""
        with self._open() as db:
            row = db.execute("SELECT s.story AS mine, s.story_id, t.data AS now FROM sessions s "
                             "LEFT JOIN stories t ON t.id = s.story_id WHERE s.id = ?", (id,)).fetchone()
        if not row:
            raise NotFound
        mine = json.loads(row["mine"])["characters"]
        if row["now"] is None:
            return {"cover": None, "people": [None] * len(mine)}
        chosen = {i["subject"]: i["id"] for i in self.images(row["story_id"]) if i["chosen"]}
        # 目印ができる前に始めたセッションでは、名前で探す
        by_name = {p["name"]: p["key"] for p in json.loads(row["now"])["characters"]}
        return {"cover": chosen.get(""),
                "people": [chosen.get(p.get("key") or by_name.get(p["name"])) for p in mine]}

    def _remove(self, files: list[str]) -> None:
        for file in files:
            try:
                (self.pictures / file).unlink(missing_ok=True)
            except OSError:
                pass  # 表示中などで消せなくても、もう使われない

    # LLM の選択と接続先

    def settings(self) -> dict:
        with self._open() as db:
            row = db.execute("SELECT data FROM settings").fetchone()
        return json.loads(row["data"]) if row else {}

    def save_settings(self, data: dict) -> None:
        with self._open(write=True) as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (1, ?)", (_dump(data),))

    # 許可した機器。token は目印のハッシュ

    def add_device(self, name: str, token: str) -> None:
        with self._open(write=True) as db:
            db.execute("INSERT INTO devices (name, token, added_at, seen_at) VALUES (?, ?, ?, ?)", (name, token, time.time(), time.time()))

    def use_device(self, token: str) -> bool:
        with self._open() as db:
            row = db.execute("SELECT id, seen_at FROM devices WHERE token = ?", (token,)).fetchone()
            if row and time.time() - row["seen_at"] > 60:
                db.execute("UPDATE devices SET seen_at = ? WHERE id = ?", (time.time(), row["id"]))
        return row is not None

    def devices(self) -> list[dict]:
        with self._open() as db:
            return [dict(r) for r in db.execute("SELECT id, name, added_at, seen_at FROM devices ORDER BY id")]

    def delete_device(self, id: int) -> None:
        with self._open(write=True) as db:
            if not db.execute("DELETE FROM devices WHERE id = ?", (id,)).rowcount:
                raise NotFound

    # 物語とプロファイル

    def _list(self, table: str, owner: str) -> list[dict]:
        with self._open() as db:
            rows = db.execute(
                f"SELECT t.*, (SELECT count(*) FROM sessions s WHERE s.{owner} = t.id) AS sessions "
                f"FROM {table} t ORDER BY t.updated_at DESC, t.id DESC").fetchall()
        return [{"id": r["id"], "sessions": r["sessions"], **json.loads(r["data"])} for r in rows]

    def _save(self, table: str, data: dict, id: int | None) -> int:
        with self._open(write=True) as db:
            if id is None:
                return db.execute(f"INSERT INTO {table} (data, updated_at) VALUES (?, ?)",
                                  (_dump(data), time.time())).lastrowid
            if not db.execute(f"UPDATE {table} SET data = ?, updated_at = ? WHERE id = ?",
                              (_dump(data), time.time(), id)).rowcount:
                raise NotFound
            return id

    def _delete(self, table: str, id: int) -> None:
        with self._open(write=True) as db:
            if not db.execute(f"DELETE FROM {table} WHERE id = ?", (id,)).rowcount:
                raise NotFound

    def stories(self):
        return self._list("stories", "story_id")

    def profiles(self):
        return self._list("profiles", "profile_id")

    def save_story(self, data, id=None):
        return self._save("stories", data, id)

    def save_profile(self, data, id=None):
        return self._save("profiles", data, id)

    def delete_story(self, id):
        files = [i["file"] for i in self.images(id)]
        self._delete("stories", id)
        self._remove(files)

    def delete_profile(self, id):
        self._delete("profiles", id)

    def delete_session(self, id):
        self._delete("sessions", id)

    # セッション

    def sessions(self, profile_id: int) -> list[dict]:
        with self._open() as db:
            rows = db.execute(
                """SELECT s.id, s.story_id, s.title, s.updated_at, json_extract(s.story, '$.title') AS story_title,
                     (SELECT max(n) FROM turns WHERE session_id = s.id) AS turns,
                     coalesce((SELECT text FROM summaries WHERE session_id = s.id ORDER BY id DESC LIMIT 1),
                              (SELECT reply FROM turns WHERE session_id = s.id ORDER BY n DESC LIMIT 1)) AS excerpt
                   FROM sessions s WHERE profile_id = ? ORDER BY s.updated_at DESC""", (profile_id,)).fetchall()
        return [{**dict(r), "excerpt": r["excerpt"][:90]} for r in rows]

    def start(self, profile_id: int, story_id: int) -> int:
        with self._open(write=True) as db:
            story = db.execute("SELECT data FROM stories WHERE id = ?", (story_id,)).fetchone()
            profile = db.execute("SELECT data FROM profiles WHERE id = ?", (profile_id,)).fetchone()
            if not story or not profile:
                raise NotFound
            count = db.execute("SELECT count(*) FROM sessions WHERE story_id = ? AND profile_id = ?",
                               (story_id, profile_id)).fetchone()[0]
            data = json.loads(story["data"])
            id = db.execute(
                "INSERT INTO sessions (profile_id, story_id, title, story, profile, updated_at) VALUES (?,?,?,?,?,?)",
                (profile_id, story_id, f"{count + 1}回目", story["data"], profile["data"], time.time())).lastrowid
            db.execute("INSERT INTO turns VALUES (?, 0, '', ?)", (id, data["opening"]))
            for person in data["characters"]:
                for secret in person["secrets"]:
                    self._add_fact(db, id, secret, [person["name"]], 0)
            return id

    def rename(self, id: int, title: str) -> None:
        with self._open(write=True) as db:
            if not db.execute("UPDATE sessions SET title = ? WHERE id = ?", (title, id)).rowcount:
                raise NotFound

    def view(self, id: int, at: int | None = None) -> dict:
        """at ターン目が終わった時点のセッション全体。"""
        with self._open() as db:
            db.execute("BEGIN")
            session = db.execute("SELECT * FROM sessions WHERE id = ?", (id,)).fetchone()
            if not session:
                raise NotFound
            now = db.execute("SELECT data FROM stories WHERE id = ?", (session["story_id"],)).fetchone()
            last = db.execute("SELECT max(n) FROM turns WHERE session_id = ?", (id,)).fetchone()[0]
            at = last if at is None else at
            turns = db.execute("SELECT n, player, reply FROM turns WHERE session_id = ? AND n <= ? ORDER BY n",
                               (id, at)).fetchall()
            facts = db.execute(
                "SELECT id, content, knowers, terms, manual, turn, coalesce(source, turn) AS source FROM facts "
                "WHERE session_id = ? AND turn <= ? AND (ended IS NULL OR ended > ?) ORDER BY turn, id",
                (id, at, at)).fetchall()
            summary = db.execute(
                "SELECT text, through, turn FROM summaries WHERE session_id = ? AND turn <= ? ORDER BY id DESC LIMIT 1",
                (id, at)).fetchone()
            through = db.execute("SELECT max(through) FROM memory_runs WHERE session_id = ? AND through <= ?",
                                 (id, at)).fetchone()[0]
            beats = db.execute("SELECT beat FROM beats WHERE session_id = ? AND turn <= ? ORDER BY beat",
                               (id, at)).fetchall()
            states = db.execute("SELECT id, subject, text, reason, manual, source FROM states "
                                "WHERE session_id = ? AND turn <= ? ORDER BY id", (id, at)).fetchall()
            questions = db.execute("SELECT id, turn, question, answer FROM questions "
                                   "WHERE session_id = ? AND turn <= ? ORDER BY id", (id, at)).fetchall()
        return {
            "id": id, "profile_id": session["profile_id"], "title": session["title"], "epoch": session["epoch"],
            "memory_error": session["memory_error"],
            "story": _with_manner(json.loads(session["story"]), now and json.loads(now["data"])), "profile": json.loads(session["profile"]),
            "last": at, "turns": [dict(t) for t in turns],
            "facts": [{**dict(f), "knowers": json.loads(f["knowers"]), "terms": json.loads(f["terms"])} for f in facts],
            "summary": dict(summary) if summary else {"text": "", "through": -1, "turn": 0},
            "remembered": -1 if through is None else through,
            "beats": [b["beat"] for b in beats],
            # 人物の心境と世の中の移り変わり。subject は人物の名前で、世の中なら空。後のものほど新しい
            "states": [dict(s) for s in states],
            "questions": [dict(q) for q in questions],
        }

    def facts_by(self, id: int, at: int) -> list[dict]:
        """at ターン目までに起きた事実。後からまとめて取り出したものも含む。"""
        with self._open() as db:
            rows = db.execute(
                "SELECT content, knowers, coalesce(source, turn) AS source FROM facts WHERE session_id = ? "
                "AND coalesce(source, turn) <= ? AND (ended IS NULL OR ended > ?) ORDER BY source, id",
                (id, at, at)).fetchall()
        return [{**dict(r), "knowers": json.loads(r["knowers"])} for r in rows]

    def add_turn(self, id: int, n: int, epoch: int, player: str, reply: str) -> None:
        """n ターン目として保存する。n 以降が既にあれば、そこまで戻してから置き換える。n ターン目でした質問は残す。"""
        with self._open(write=True) as db:
            last = self._guard(db, id, epoch)
            if n < 1 or n > last + 1:
                raise Conflict
            if n <= last:
                self._rewind(db, id, n - 1, asked=n)
            db.execute("INSERT INTO turns VALUES (?,?,?,?)", (id, n, player, reply))
            db.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (time.time(), id))

    def rewind(self, id: int, to: int) -> None:
        with self._open(write=True) as db:
            last = self._guard(db, id)
            if not 0 <= to < last:
                raise Conflict
            self._rewind(db, id, to)
            db.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (time.time(), id))

    @staticmethod
    def _guard(db, id: int, epoch: int | None = None) -> int:
        row = db.execute("SELECT epoch, (SELECT max(n) FROM turns WHERE session_id = s.id) AS last "
                         "FROM sessions s WHERE id = ?", (id,)).fetchone()
        if not row:
            raise NotFound
        if epoch is not None and row["epoch"] != epoch:
            raise Conflict
        return row["last"]

    @staticmethod
    def _rewind(db, id: int, to: int, asked: int | None = None) -> None:
        db.execute("DELETE FROM turns WHERE session_id = ? AND n > ?", (id, to))
        db.execute("DELETE FROM facts WHERE session_id = ? AND turn > ?", (id, to))
        db.execute("UPDATE facts SET ended = NULL WHERE session_id = ? AND ended > ?", (id, to))
        db.execute("DELETE FROM summaries WHERE session_id = ? AND turn > ?", (id, to))
        db.execute("DELETE FROM memory_runs WHERE session_id = ? AND through > ?", (id, to))
        db.execute("DELETE FROM beats WHERE session_id = ? AND turn > ?", (id, to))
        db.execute("DELETE FROM states WHERE session_id = ? AND turn > ?", (id, to))
        db.execute("DELETE FROM questions WHERE session_id = ? AND turn > ?", (id, to if asked is None else asked))
        # 裏で動いている記憶の更新が、消えたターンの内容を書き込まないようにする
        db.execute("UPDATE sessions SET epoch = epoch + 1, memory_error = '' WHERE id = ?", (id,))

    # 語り手への質問

    def add_question(self, id: int, turn: int, epoch: int, question: str, answer: str) -> None:
        with self._open(write=True) as db:
            if self._guard(db, id, epoch) != turn:
                raise Conflict
            db.execute("INSERT INTO questions (session_id, turn, question, answer) VALUES (?,?,?,?)",
                       (id, turn, question, answer))

    def delete_question(self, id: int, question_id: int) -> None:
        with self._open(write=True) as db:
            if not db.execute("DELETE FROM questions WHERE id = ? AND session_id = ?", (question_id, id)).rowcount:
                raise NotFound

    # 記憶

    @staticmethod
    def _add_fact(db, id, content, knowers, turn, manual=False, source=None, terms=()) -> None:
        db.execute("INSERT INTO facts (session_id, content, knowers, manual, turn, source, terms) VALUES (?,?,?,?,?,?,?)",
                   (id, content, _dump(knowers), int(manual), turn, turn if source is None else source, _dump(list(terms))))

    def edit_fact(self, id: int, fact_id: int | None, content: str | None, knowers: list[str]) -> None:
        """手での追加・修正・削除(content が None)。今のターンに結び付ける。"""
        with self._open(write=True) as db:
            last = self._guard(db, id)
            if fact_id is not None and not db.execute(
                    "UPDATE facts SET ended = ? WHERE id = ? AND session_id = ? AND ended IS NULL",
                    (last, fact_id, id)).rowcount:
                raise Conflict
            if content is not None:
                # 知っている人物だけを直したなら、検索用の言葉はそのまま使える
                same = db.execute("SELECT terms FROM facts WHERE id = ? AND content = ?", (fact_id, content)).fetchone()
                self._add_fact(db, id, content, knowers, last, manual=True, terms=json.loads(same["terms"]) if same else ())

    def edit_summary(self, id: int, text: str) -> None:
        with self._open(write=True) as db:
            last = self._guard(db, id)
            row = db.execute("SELECT through FROM summaries WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                             (id,)).fetchone()
            db.execute("INSERT INTO summaries (session_id, text, through, turn) VALUES (?,?,?,?)",
                       (id, text, row["through"] if row else -1, last))

    def edit_state(self, id: int, subject: str, text: str) -> None:
        """手で直した心境。空なら設定のままに戻す。"""
        with self._open(write=True) as db:
            last = self._guard(db, id)
            db.execute("INSERT INTO states (session_id, subject, text, reason, manual, turn, source) VALUES (?,?,?,'',1,?,?)",
                       (id, subject, text, last, last))

    def remember(self, id: int, epoch: int, through: int, facts, changed, learned, beats, shifts=()) -> None:
        """through ターン目までを読んで得た記憶を加える。

        facts: [(内容, 知っている人物, 起きたターン, 検索用の言葉)]、changed: [事実の id]、learned: {事実の id: 加わった人物}
        shifts: [(人物の名前か空, 新しい心境, 理由, 起きたターン, もとにした心境の id か None)]
        """
        with self._open(write=True) as db:
            self._guard(db, id, epoch)
            current = {r["id"]: r for r in db.execute(
                "SELECT * FROM facts WHERE session_id = ? AND ended IS NULL", (id,))}
            for fact_id in set(changed) | set(learned):
                fact = current.get(fact_id)
                ends = fact_id in changed
                if not fact or (ends and fact["manual"]):
                    continue  # 手で直した事実は AI に消させない
                if ends:
                    db.execute("UPDATE facts SET ended = ? WHERE id = ?", (max(through, fact["turn"]), fact_id))
                    continue
                known = json.loads(fact["knowers"])
                more = [k for k in learned[fact_id] if k not in known]
                if more:
                    turn = max(through, fact["turn"])
                    db.execute("UPDATE facts SET ended = ? WHERE id = ?", (turn, fact_id))
                    self._add_fact(db, id, fact["content"], known + more, turn, fact["manual"],
                                   terms=json.loads(fact["terms"]))
            for content, knowers, source, terms in facts:
                self._add_fact(db, id, content, knowers, through, source=source, terms=terms)
            for beat in beats:
                db.execute("INSERT OR IGNORE INTO beats VALUES (?,?,?)", (id, beat, through))
            for subject, text, reason, source, based_on in shifts:
                latest = db.execute("SELECT max(id) FROM states WHERE session_id = ? AND subject = ?",
                                    (id, subject)).fetchone()[0]
                if latest == based_on:  # 読んでいる間に手で直されていたら、直したほうを残す
                    db.execute("INSERT INTO states (session_id, subject, text, reason, manual, turn, source) "
                               "VALUES (?,?,?,?,0,?,?)", (id, subject, text, reason, through, source))
            db.execute("INSERT INTO memory_runs VALUES (?,?)", (id, through))
            db.execute("UPDATE sessions SET memory_error = '' WHERE id = ?", (id,))

    def summarize(self, id: int, epoch: int, text: str, through: int, based_on: dict) -> None:
        with self._open(write=True) as db:
            self._guard(db, id, epoch)
            latest = db.execute("SELECT text, through, turn FROM summaries WHERE session_id = ? "
                                "ORDER BY id DESC LIMIT 1", (id,)).fetchone()
            if latest and dict(latest) != based_on:
                raise Conflict  # 要約している間に手で直された
            db.execute("INSERT INTO summaries (session_id, text, through, turn) VALUES (?,?,?,?)",
                       (id, text, through, max(through, based_on["turn"])))

    def memory_failed(self, id: int, epoch: int, message: str) -> None:
        with self._open(write=True) as db:
            db.execute("UPDATE sessions SET memory_error = ? WHERE id = ? AND epoch = ?", (message, id, epoch))
