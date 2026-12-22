"""Личный Telegram-тренажёр. Запуск: BOT_TOKEN=… python bot.py. Данные не отправляются третьим лицам, кроме Telegram."""
from __future__ import annotations

import argparse
import hashlib
import html
import http.client
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
TICKETS = "Решать билеты"
WEAK = "Работа над ошибками"


class UserError(ValueError):
    """Безопасное пояснение, которое можно показать пользователю."""


class Bank:
    def __init__(self, rows: list[dict], strict: bool = True, root: Path | None = None):
        self.root = Path(root or ROOT).resolve()
        self.demo = False
        self.by_id: dict[str, dict] = {}
        self.tickets: dict[int, list[str]] = {}
        topics = set()
        if not isinstance(rows, list) or not rows:
            raise ValueError("Банк должен быть непустым массивом вопросов.")
        for ix, q in enumerate(rows):
            try:
                if not isinstance(q, dict):
                    raise ValueError("ожидается объект")
                t, n, opts, key = q["ticket"], q["number"], q["options"], q["correct"]
                if not (type(t) is int and type(n) is int and 1 <= t <= 40 and 1 <= n <= 20):
                    raise ValueError("неверный номер билета/вопроса")
                qid = f"t{t:02}q{n:02}"
                if q.get("id") != qid or qid in self.by_id:
                    raise ValueError(f"{qid}: неверный или повторный id")
                for k in ("question", "explanation", "source"):
                    if not isinstance(q.get(k), str) or not q[k].strip():
                        raise ValueError(f"{qid}: пустое поле {k}")
                if not isinstance(opts, list) or not 2 <= len(opts) <= 10 or not all(isinstance(s, str) and s.strip() for s in opts):
                    raise ValueError(f"{qid}: требуется от 2 до 10 непустых вариантов")
                if type(key) is not int or not 0 <= key < len(opts):
                    raise ValueError(f"{qid}: ответ вне диапазона")
                ts = q.get("topics")
                if not isinstance(ts, list) or not ts or not all(isinstance(z,str) and z.strip() == z and z for z in ts) or len(set(ts)) != len(ts):
                    raise ValueError(f"{qid}: пустые / повторные темы")
                img = q["image"]
                if img is not None:
                    if not isinstance(img,str) or not img.strip() or Path(img).is_absolute() or "\\" in img:
                        raise ValueError(f"{qid}: нужен относительный путь к рисунку")
                    path = (self.root / img).resolve()
                    if not path.is_relative_to(self.root) or not path.is_file() or path.stat().st_size == 0:
                        raise ValueError(f"{qid}: нет рисунка {img} или путь вне папки проекта")
                self.by_id[qid] = q
                self.tickets.setdefault(t, []).append(qid)
                topics.update(ts)
            except (KeyError, TypeError, ValueError) as err:
                raise ValueError(f"Вопрос в строке {ix + 1}: {err}") from err
        if strict and (len(self.by_id) != 800 or len(self.tickets) != 40 or any(len(ids) != 20 for ids in self.tickets.values())):
            raise ValueError(f"Неполный банк: {len(self.by_id)} вопросов, {len(self.tickets)} билетов; требуется ровно 40 × 20.")
        self.tickets = {t: sorted(ids) for t, ids in sorted(self.tickets.items())}
        self.topics = tuple(sorted(topics))
        # A re-import can change the asset directory without changing the meanings.
        # Fingerprint actual diagram bytes, not a random bundle path; hash repeated assets just once.
        image_hashes={}
        for q in self.by_id.values():
            rel=q["image"]
            if rel and rel not in image_hashes:
                digest=hashlib.sha256()
                with (self.root/rel).open("rb") as stream:
                    for part in iter(lambda: stream.read(1024*1024),b""): digest.update(part)
                image_hashes[rel]=digest.hexdigest()
        core = {k:[v['question'],v['options'],v['correct'],sorted(v['topics']),image_hashes.get(v['image'])] for k,v in sorted(self.by_id.items())}
        self.digest = hashlib.sha256(json.dumps(core, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    @classmethod
    def load(cls, path, strict=True, root=None):
        return cls(json.loads(Path(path).read_text(encoding="utf-8-sig")), strict=strict, root=root)


@dataclass
class Session:
    sid: str
    uid: int
    mode: str
    target: str
    ids: list[str]
    pos: int
    answers: dict[str,int]
    finished: bool


class Store:
    def __init__(self, path, bank: Bank):
        self.bank = bank
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(
            sid TEXT PRIMARY KEY,uid INTEGER NOT NULL,mode TEXT NOT NULL,target TEXT NOT NULL,
            ids TEXT NOT NULL,pos INTEGER NOT NULL DEFAULT 0,answers TEXT NOT NULL DEFAULT '{}',finished INTEGER NOT NULL DEFAULT 0);
        CREATE UNIQUE INDEX IF NOT EXISTS one_open ON sessions(uid,mode,target) WHERE finished=0;
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,uid INTEGER NOT NULL,sid TEXT NOT NULL,qid TEXT NOT NULL,
            correct INTEGER NOT NULL, UNIQUE(sid,qid));
        CREATE INDEX IF NOT EXISTS events_uid_qid ON events(uid,qid);
        CREATE TABLE IF NOT EXISTS panels(uid INTEGER PRIMARY KEY, nonce TEXT NOT NULL, mid INTEGER NOT NULL, kind TEXT NOT NULL);
        """)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO meta VALUES('bank',?)", (bank.digest,))
        if self.db.execute("SELECT v FROM meta WHERE k='bank'").fetchone()[0] != bank.digest:
            raise ValueError("Содержание банка изменилось. Сохраните имеющуюся БД и задайте новый DB_PATH, чтобы не перепутать старые ответы.")
        # Earlier releases never stored dates. A side table keeps that history
        # intact; do not guess a finish date for a legacy session.
        self.db.execute("""CREATE TABLE IF NOT EXISTS completion_times(
            sid TEXT PRIMARY KEY, finished_at INTEGER NOT NULL)""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS profile_sessions
            ON sessions(uid,mode,finished)""")
        self.profile_offset = self._profile_offset(os.getenv("PDD_UTC_OFFSET", "+05:00"))

        # No names, Telegram handles or action log are needed for audience totals.
        # Legacy members are known, but their old visit dates are not.
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS visitors(
                uid INTEGER PRIMARY KEY, first_seen INTEGER, last_seen INTEGER)""")
            self.db.execute("""INSERT OR IGNORE INTO visitors(uid)
                SELECT uid FROM panels WHERE uid>0
                UNION SELECT uid FROM sessions WHERE uid>0
                UNION SELECT uid FROM events WHERE uid>0""")

    def touch_user(self, uid):
        """Record one authenticated private interaction, never an unsolicited update."""
        if type(uid) is not int or uid <= 0 or uid >= 2**63:
            raise ValueError("Invalid private user ID")
        now = int(time.time())
        with self.db:
            self.db.execute("""INSERT INTO visitors(uid,first_seen,last_seen) VALUES(?,?,?)
                ON CONFLICT(uid) DO UPDATE SET last_seen=excluded.last_seen
                WHERE visitors.last_seen IS NULL OR visitors.last_seen < excluded.last_seen""",
                (uid, now, now))

    def users_stats(self):
        """Anonymous global counters; time windows use local calendar days."""
        now = int(time.time())
        day0 = ((now + self.profile_offset) // 86400) * 86400 - self.profile_offset
        week0 = day0 - 6 * 86400
        # A single SELECT gives a consistent snapshot even as other sessions finish.
        row = self.db.execute("""
            WITH audience AS (
                SELECT COUNT(*) AS users_total, COUNT(last_seen) AS tracked_users,
                    COUNT(CASE WHEN last_seen BETWEEN :day AND :now THEN 1 END) AS active_today,
                    COUNT(CASE WHEN last_seen BETWEEN :week AND :now THEN 1 END) AS active_7d,
                    COUNT(CASE WHEN first_seen BETWEEN :day AND :now THEN 1 END) AS new_today,
                    COUNT(CASE WHEN first_seen BETWEEN :week AND :now THEN 1 END) AS new_7d
                FROM visitors
            ), learning AS (
                SELECT COUNT(DISTINCT uid) AS learning_users,
                    COUNT(CASE WHEN mode='ticket' AND finished=1 THEN 1 END) AS tickets_finished,
                    COUNT(CASE WHEN mode='practice' AND finished=1 THEN 1 END) AS practice_finished,
                    COUNT(CASE WHEN mode='ticket' AND finished=0 THEN 1 END) AS open_tickets
                FROM sessions WHERE mode IN ('ticket','practice')
            ), results AS (
                SELECT s.sid, s.mode, COUNT(*) AS n, SUM(e.correct) AS good
                FROM sessions s JOIN events e ON e.sid=s.sid AND e.uid=s.uid
                WHERE s.finished=1 AND s.mode IN ('ticket','practice')
                GROUP BY s.sid, s.mode
            ), answers AS (
                SELECT COALESCE(SUM(n),0) AS answers_total,
                    COALESCE(SUM(good),0) AS answers_correct,
                    COUNT(CASE WHEN mode='ticket' AND n=good THEN 1 END) AS tickets_perfect
                FROM results
            )
            SELECT * FROM audience CROSS JOIN learning CROSS JOIN answers
            """, {"now": now, "day": day0, "week": week0}).fetchone()
        return dict(row)

    @staticmethod
    def _profile_offset(value):
        """Fixed local offset in seconds. No system time zone database needed."""
        m = re.fullmatch(r"([+-])(\d{2}):(\d{2})", value.strip())
        if not m:
            raise ValueError("PDD_UTC_OFFSET: укажите смещение в формате +05:00.")
        h, minutes = int(m[2]), int(m[3])
        if h > 14 or minutes > 59 or (h == 14 and minutes):
            raise ValueError("PDD_UTC_OFFSET: допустимый диапазон от -14:00 до +14:00.")
        return (1 if m[1] == "+" else -1) * (3600 * h + 60 * minutes)

    def profile(self, uid):
        """Per-user metrics; only completed sessions count. Dates start on upgrade."""
        with self.db:
            tickets = self.db.execute("""
                SELECT s.target, c.finished_at, MAX(e.seq) AS last_event,
                       CASE WHEN MIN(e.correct) = 1 THEN 1 ELSE 0 END AS perfect
                  FROM sessions s
                  LEFT JOIN completion_times c ON c.sid = s.sid
                  LEFT JOIN events e ON e.sid = s.sid AND e.uid = s.uid
                 WHERE s.uid=? AND s.mode='ticket' AND s.finished=1
                 GROUP BY s.sid ORDER BY last_event, s.sid
                """, (uid,)).fetchall()
            by_question = self.question_stats(uid)

        now_day = (int(time.time()) + self.profile_offset) // 86400
        dates = sorted({(r["finished_at"] + self.profile_offset) // 86400 for r in tickets
                        if r["finished_at"] is not None})
        run = best = 0
        previous = None
        for day in dates:
            if day > now_day: break
            run = run + 1 if previous is not None and day == previous + 1 else 1
            best = max(best, run)
            previous = day
        active_days = run if previous in (now_day, now_day - 1) else 0
        perfect_run = 0
        for r in reversed(tickets):
            if not r["perfect"]: break
            perfect_run += 1

        # Number of distinct questions prevents repeated answers to a single
        # question from defining a whole topic as strong or weak.
        totals = {}
        attempts = correct = 0
        for qid, (wrong, n, _) in by_question.items():
            attempts += n; correct += n - wrong
            for topic in self.bank.by_id[qid]["topics"]:
                a = totals.setdefault(topic, [0, 0, 0])
                a[0] += n - wrong; a[1] += n; a[2] += 1
        ranked = [(t, good, n) for t, (good, n, unique) in totals.items()
                  if n >= 5 and unique >= 3]
        strong = sorted((r for r in ranked if 5*r[1] >= 4*r[2]),
                        key=lambda r: (-r[1]/r[2], -r[2], r[0]))
        weak = sorted((r for r in ranked if 10*r[1] < 7*r[2]),
                      key=lambda r: (r[1]/r[2], -r[2], r[0]))
        return {
            "tickets_total": len(tickets),
            "tickets_unique": len({r["target"] for r in tickets}),
            "tickets_perfect": sum(r["perfect"] for r in tickets),
            "perfect_streak": perfect_run,
            "dated_tickets": sum(r["finished_at"] is not None for r in tickets),
            "streak_days": active_days, "best_streak_days": best,
            "strong": strong[:3], "weak": weak[:3],
            "correct_answers": correct, "total_answers": attempts,
        }

    def get(self, uid, sid):
        row = self.db.execute("SELECT * FROM sessions WHERE uid=? AND sid=?", (uid,sid)).fetchone()
        if row is None:
            raise UserError("Эта попытка недоступна.")
        return Session(row["sid"],row["uid"],row["mode"],row["target"],json.loads(row["ids"]),row["pos"],json.loads(row["answers"]),bool(row["finished"]))

    def _lock_session_write(self):
        # sqlite3 begins a deferred transaction at the first write, not the
        # preceding SELECT. Reserve the writer before any read-modify-write.
        if not self.db.in_transaction:
            self.db.execute("BEGIN IMMEDIATE")

    def _open(self, uid, mode, target, ids):
        with self.db:
            self._lock_session_write()
            row = self.db.execute("SELECT sid FROM sessions WHERE uid=? AND mode=? AND target=? AND NOT finished", (uid,mode,target)).fetchone()
            if row:
                return self.get(uid,row[0])
            if not ids:
                raise UserError("Для этой тренировки пока нет вопросов.")
            sid = secrets.token_hex(7)
            self.db.execute("INSERT INTO sessions(sid,uid,mode,target,ids) VALUES(?,?,?,?,?)", (sid,uid,mode,target,json.dumps(ids)))
            return self.get(uid,sid)

    def ticket(self, uid, ticket):
        if ticket not in self.bank.tickets:
            raise UserError("Билет не найден.")
        return self._open(uid,"ticket",str(ticket),self.bank.tickets[ticket])

    def question_stats(self, uid):
        """{id: (ошибок, попыток, ошибся в последний раз)}. Только завершённые сессии."""
        rows = self.db.execute("""WITH c AS (SELECT qid,COUNT(*) n,SUM(1-correct) w,MAX(seq) last
          FROM events WHERE uid=? GROUP BY qid) SELECT c.qid,w,n,e.correct FROM c JOIN events e ON e.seq=c.last""",(uid,))
        return {r[0]:(r[1],r[2],not bool(r[3])) for r in rows}

    def topic_stats(self, uid):
        sums = {}
        for qid, (wrong,n,_) in self.question_stats(uid).items():
            for topic in self.bank.by_id[qid]["topics"]:
                a = sums.setdefault(topic, [0,0]); a[0] += wrong; a[1] += n
        return sorted(((t,w,n) for t,(w,n) in sums.items() if w),key=lambda x:(-x[1]/x[2],-x[1],x[0]))

    def practice(self, uid, topic=None):
        if topic is not None and topic not in self.bank.topics:
            raise UserError("Тема не найдена.")
        stats = self.question_stats(uid)
        pool = [qid for qid,q in self.bank.by_id.items() if
            (topic in q["topics"] if topic is not None else stats.get(qid,(0,0,False))[0] > 0)]
        def rank(qid):
            wrong,n,latest = stats.get(qid,(0,0,False))
            # Сначала нерешённые ошибки, затем частые; для остальных — наименее изученные.
            return (-int(latest), -wrong/max(1,n), -wrong, n, qid)
        ids = sorted(pool, key=rank)
        return self._open(uid,"practice",topic if topic is not None else "",ids[:20])

    def move(self, uid, sid, pos):
        with self.db:
            self._lock_session_write()
            s=self.get(uid,sid)
            if s.finished or type(pos) is not int or not 0 <= pos < len(s.ids):
                raise UserError("Вопрос недоступен. Откройте актуальную попытку.")
            self.db.execute("UPDATE sessions SET pos=? WHERE sid=? AND uid=? AND NOT finished",(pos,sid,uid))
            return self.get(uid,sid)

    def answer(self, uid, sid, pos, choice):
        with self.db:
            self._lock_session_write()
            s = self.get(uid,sid)
            if s.finished or type(pos) is not int or not 0 <= pos < len(s.ids) or pos != s.pos:
                raise UserError("Эта карточка уже не активна.")
            q = self.bank.by_id[s.ids[pos]]
            if type(choice) is not int or not 0 <= choice < len(q["options"]):
                raise UserError("Нет такого варианта.")
            s.answers[s.ids[pos]] = choice
            self.db.execute("UPDATE sessions SET answers=? WHERE sid=? AND uid=? AND NOT finished", (json.dumps(s.answers),sid,uid))
        return self.get(uid,sid)

    @staticmethod
    def next_gap(s):
        return next(((s.pos+i)%len(s.ids) for i in range(1,len(s.ids)+1) if s.ids[(s.pos+i)%len(s.ids)] not in s.answers),None)

    def wrong(self, s):
        if not s.finished: raise UserError("Разбор откроется после завершения.")
        return [i for i,qid in enumerate(s.ids) if s.answers[qid] != self.bank.by_id[qid]["correct"]]

    def finish(self,uid,sid):
        with self.db:
            self._lock_session_write()
            s = self.get(uid,sid)
            if s.finished: return s
            missing = [str(i+1) for i,qid in enumerate(s.ids) if qid not in s.answers]
            if missing:
                raise UserError("Остались вопросы: " + ", ".join(missing) + ". Ответьте на каждый.")
            marked = self.db.execute("UPDATE sessions SET finished=1 WHERE uid=? AND sid=? AND finished=0", (uid,sid))
            if not marked.rowcount:
                return self.get(uid,sid)
            self.db.execute("INSERT INTO completion_times(sid,finished_at) VALUES(?,?)", (sid, int(time.time())))
            self.db.executemany("INSERT INTO events(uid,sid,qid,correct) VALUES(?,?,?,?)",[(uid,sid,qid,int(s.answers[qid]==self.bank.by_id[qid]["correct"])) for qid in s.ids])
        return self.get(uid,sid)

    def latest_finished(self,uid,ticket):
        r=self.db.execute("SELECT sid FROM sessions WHERE uid=? AND mode='ticket' AND target=? AND finished ORDER BY rowid DESC LIMIT 1",(uid,str(ticket))).fetchone()
        return r[0] if r else None

    def panel(self,uid):
        return self.db.execute("SELECT nonce,mid,kind FROM panels WHERE uid=?",(uid,)).fetchone()

    def save_panel(self,uid,nonce,mid,kind):
        with self.db: self.db.execute("INSERT OR REPLACE INTO panels VALUES(?,?,?,?)",(uid,nonce,mid,kind))


def esc(value):
    return html.escape(str(value), quote=False)


def visible_units(markup):
    """Conservative Telegram length after HTML entities/tags have been parsed."""
    shown=html.unescape(re.sub(r"<[^>]*>", "", markup))
    return len(shown.encode("utf-16-le"))//2


def chunks(seq,n):
    return [seq[i:i+n] for i in range(0,len(seq),n)]


class DeliveryUnconfirmed(ConnectionError):
    """The API may have sent a new panel; replay could duplicate it."""


# Use fixed diagnostic categories only. Descriptions can echo Telegram data.
def api_reason(description):
    value=description.lower()
    for category,parts in (
        ("panel-uneditable",("message to edit not found","message can't be edited","message cannot be edited",
                              "message_id_invalid","message id is invalid","message identifier is not specified",
                              "there is no text in the message to edit","there is no caption in the message to edit")),
        ("unchanged",("message is not modified",)),
        ("markup-invalid",("can't parse entities","button_data_invalid","reply markup","inline keyboard")),
        ("size-limit",("too long","too big","too large")),
        ("media-invalid",("wrong file","invalid file","image_process_failed","photo_invalid_dimensions")),
        ("inaccessible-chat",("chat not found","bot was blocked","user is deactivated","bot can't initiate")),
    ):
        if any(part in value for part in parts): return category
    return "unspecified"


class TelegramError(Exception):
    def __init__(self,code,description,delay=None):
        super().__init__(f"Telegram {code}: {api_reason(description)}")
        self.code, self.description, self.delay = code, description, delay


class Telegram:
    def __init__(self,token):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+",token):
            raise ValueError("Нужен новый токен от @BotFather в переменной BOT_TOKEN.")
        self.__base = f"https://api.telegram.org/bot{token}/"

    def call(self,method,params=None,photo=None):
        params = dict(params or {})
        if photo is None:
            data=json.dumps(params,ensure_ascii=False).encode()
            ctype="application/json"
        else:
            boundary="pdd"+secrets.token_hex(18)
            out=io.BytesIO()
            def put(s): out.write(s.encode("utf-8"))
            for k,v in params.items():
                put(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n')
                put(v if isinstance(v,str) else json.dumps(v,ensure_ascii=False))
                put("\r\n")
            field = "photo" if method == "sendPhoto" else "picture"
            put(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="card.png"\r\nContent-Type: image/png\r\n\r\n')
            out.write(photo); put(f"\r\n--{boundary}--\r\n")
            ctype=f"multipart/form-data; boundary={boundary}"; data=out.getvalue()
        req=urllib.request.Request(self.__base+method,data=data,headers={"Content-Type":ctype},method="POST")
        status=0
        try:
            with urllib.request.urlopen(req,timeout=55) as resp:
                raw=resp.read()
        except urllib.error.HTTPError as ex:
            status=ex.code
            try:
                with ex: raw=ex.read()
            except (OSError,http.client.HTTPException):
                raise TelegramError(status,"HTTP error") from None
        except (urllib.error.URLError,OSError,http.client.HTTPException) as ex:
            # Never log a request URL, response body or partial bytes.
            raise ConnectionError("Telegram недоступен: " + type(ex).__name__) from None
        try: d=json.loads(raw)
        except (ValueError,TypeError): d=None
        if not isinstance(d,dict) or type(d.get("ok")) is not bool:
            if status: raise TelegramError(status,"HTTP error")
            raise ConnectionError("Telegram: ответ не подтверждён.")
        if status or not d["ok"]:
            code=d.get("error_code"); opts=d.get("parameters")
            wait=opts.get("retry_after") if isinstance(opts,dict) else None
            raise TelegramError(code if type(code) is int else (status or 500),
                                str(d.get("description","API error")),wait if type(wait) is int and wait>0 else None)
        if "result" not in d:
            raise ConnectionError("Telegram: результат не подтверждён.")
        return d.get("result")


class App:
    def __init__(self,api,store):
        self.api,self.store,self.bank = api,store,store.bank

    def _menu_banner(self):
        """Stable neutral graphic: leaving a question must never leave its diagram on screen."""
        if not hasattr(self, "_banner_bytes"):
            from PIL import Image, ImageDraw, ImageFont
            im = Image.new("RGB", (880, 148), "#F1F5FC")
            try:
                d = ImageDraw.Draw(im)
                d.rounded_rectangle((36,30,124,118), radius=25, fill="#0867D9")
                d.line([(56,98),(70,51)], fill="white", width=5)
                d.line([(104,98),(90,51)], fill="white", width=5)
                for y in (57,74,91): d.line((80,y,80,y+7),fill="white",width=3)
                fdir=ROOT/"assets"/"fonts"
                title=ImageFont.truetype(str(fdir/"Inter_700Bold.ttf"),42)
                sub=ImageFont.truetype(str(fdir/"Inter_400Regular.ttf"),22)
                d.text((154,72),"ПДД / ПРАКТИКА",font=title,fill="#16263B",anchor="lm")
                d.text((835,74),"by loonya",font=sub,fill="#455E7D",anchor="rm")
                out=io.BytesIO(); im.save(out, format="PNG")
                self._banner_bytes=out.getvalue()
            finally:
                im.close()
        return self._banner_bytes

    def _render(self,uid,body,rows,*,photo=None,fallback=None,fresh=False):
        """Maintain one bot-owned message. Change its id only on a confirmed replacement."""
        prev=self.store.panel(uid)
        # Only a Telegram-confirmed integer from panel storage can be edited/deleted.
        cached=prev["mid"] if prev else None
        old_id=cached if type(cached) is int and cached>0 else 0
        old_kind=prev["kind"] if old_id else None
        nonce=secrets.token_hex(4)
        markup={"inline_keyboard":[[{"text":str(label),"callback_data":nonce+":"+action}
                                    for label,action in row] for row in rows if row]}
        base={"chat_id":uid,"reply_markup":markup}

        def text_target(text):
            if not fresh and old_kind in ("photo","banner") and visible_units(text)<=1024:
                try:
                    return ("banner",text,self._menu_banner())
                except (ImportError,OSError,ValueError):
                    pass
            return ("text",text,None)

        def display(target,editing):
            kind,text,data=target
            pa=dict(base)
            if editing: pa["message_id"]=old_id
            if kind=="text":
                pa.update(text=text,parse_mode="HTML")
                return self.api.call("editMessageText" if editing else "sendMessage",pa)
            if editing and kind==old_kind=="banner":
                pa.update(caption=text,parse_mode="HTML")
                return self.api.call("editMessageCaption",pa)
            if editing:
                pa["media"]={"type":"photo","media":"attach://picture","caption":text,"parse_mode":"HTML"}
                return self.api.call("editMessageMedia",pa,photo=data)
            pa.update(caption=text,parse_mode="HTML")
            return self.api.call("sendPhoto",pa,photo=data)

        def send_new(target):
            # A network interruption can happen after Telegram already accepted a send.
            try: return display(target,False),False
            except TelegramError as ex:
                # A 5xx gateway response does not prove a send failed upstream.
                if not 500<=ex.code<600: raise
                raise DeliveryUnconfirmed("Новая панель не подтверждена Telegram.") from None
            except ConnectionError:
                raise DeliveryUnconfirmed("Новая панель не подтверждена Telegram.") from None

        def deliver(target):
            # Explicit commands should answer below the command; buttons edit in place.
            edit=bool(not fresh and old_id and not (target[0]=="text" and old_kind!="text"))
            if not edit: return send_new(target)
            try:
                return display(target,edit),edit
            except TelegramError as ex:
                reason=api_reason(ex.description)
                if ex.code!=400 or reason!="panel-uneditable": raise
                logging.info("Telegram 400 · panel-uneditable: создаётся новая панель.")
                return send_new(target)

        target=("photo",body,photo) if photo is not None else text_target(body)
        try:
            result,edited=deliver(target)
        except TelegramError as ex:
            if target[0]=="text" or ex.code not in (400,413):
                raise
            # Invalid or rejected media: keep all navigation and distinguish absent diagrams.
            recovery=fallback or body
            target=text_target(recovery) if target[0]=="photo" else ("text",recovery,None)
            try:
                result,edited=deliver(target)
            except TelegramError as retry:
                if target[0]!="banner" or retry.code not in (400,413): raise
                target=("text",recovery,None)
                result,edited=deliver(target)

        mid=(result.get("message_id") if isinstance(result,dict) else None)
        if edited and not mid: mid=old_id
        if type(mid) is not int or mid<=0:
            raise DeliveryUnconfirmed("Telegram не подтвердил номер панели.")
        self.store.save_panel(uid,nonce,mid,target[0])
        if not edited and old_id and old_id!=mid:
            # Never delete a user's command, or clean up before the new panel is acknowledged.
            try: self.api.call("deleteMessage",{"chat_id":uid,"message_id":old_id})
            except (TelegramError,ConnectionError):
                logging.info("Старая панель осталась в чате; кнопки уже неактивны.")

    def home(self,uid,*,fresh=False):
        text=("<b>🚦 ПДД от Луни</b>\n\n"
              "Не просто решай билеты. Готовься по своим ошибкам.\n\n"
              "🎯 <b>Слабые темы</b> — бот анализирует ошибки и подбирает отдельную тренировку.\n"
              "📊 <b>Твой профиль</b> — точность, сильные и слабые темы, решённые билеты и стрик.\n"
              "🎫 <b>800 вопросов · 40 билетов</b> со схемами и разбором ответов.\n\n"
              "Всё в Telegram. <i>Источник: /source</i>")
        if self.bank.demo:
            text="<b>ДЕМО · 1 авторский билет</b>\nНе экзаменационные вопросы.\n\n"+text
        self._render(uid,text,[[("🎫 "+TICKETS,"tickets")],[("🎯 "+WEAK,"weak:0"),("👤 Профиль","profile")],
                               [("Почему именно мы?","why")]],fresh=fresh)

    def why(self,uid):
        text=("<b>Почему именно мы?</b>\n\n"
              "В Дром ПДД тоже есть работа над ошибками. Здесь главное — понять, <b>что повторить дальше</b>.\n\n"
              "🎯 Путаешь очерёдность на перекрёстках? Бот покажет, как часто ты ошибаешься в этой теме. Выбери её и решай только такие вопросы.\n\n"
              "📊 В профиле видно, какие темы уже даются легко, а где точность пока проседает. Там же видно, сколько билетов ты закончил и сколько дней подряд их решаешь.\n\n"
              "Чистые карточки, крупные схемы и минимум кнопок. Всё в одном сообщении: листаешь билет, а не переписку.")
        self._render(uid,text,[[("🎯 Мои ошибки","weak:0")],[("‹ В меню","home")]])

    def profile(self,uid,*,fresh=False):
        p=self.store.profile(uid)
        lines=["<b>👤 Твой профиль</b>","",
               f"🎫 <b>Билеты:</b> {p['tickets_unique']} из {len(self.bank.tickets)} разных",
               f"Всего завершено: {p['tickets_total']} · без ошибок: {p['tickets_perfect']}",
               f"🔥 <b>Серия:</b> {p['streak_days']} дн. подряд · рекорд: {p['best_streak_days']} дн.",
               f"🏆 <b>Без ошибок подряд:</b> {p.get('perfect_streak', 0)}"]
        if p['total_answers']:
            n=p['total_answers']; k=p['correct_answers']
            lines.append(f"Точность: {100*k/n:.0f}% ({k}/{n})")
        if p.get('dated_tickets',p['tickets_total'])<p['tickets_total']:
            lines.append("<i>Старые билеты учтены в итогах, но без даты для серии.</i>")
        for name,key in [("💪 Сильные темы","strong"),("🎯 Стоит повторить","weak")]:
            lines.extend(["",f"<b>{name}</b>"])
            for topic,correct,n in p[key][:3]:
                lines.append(f"• {esc(topic)}: {100*correct/n:.0f}% ({correct}/{n})")
            if not p[key]: lines.append("Пока нет" if p['total_answers'] else "Пока нет ответов")
        lines+=["","<i>Для оценки темы: от 5 ответов на 3 разных вопроса.</i>"]
        self._render(uid,"\n".join(lines),[[("🎫 Билеты","tickets"),("🎯 Ошибки","weak:0")],[("‹ В меню","home")]],fresh=fresh)

    # Match the Telegram-authenticated sender's numeric id, not a username, forwarded
    # origin, callback arguments or nickname. The allowlisted id need not appear in source.
    _USERS_ADMIN_DIGEST = "7189a5a972e0a219e40d87deba1ef7329c8ead0c1519e255f618f37aeb879aef"

    def _users_allowed(self, uid):
        return (type(uid) is int and uid > 0 and
                hashlib.sha256(str(uid).encode("ascii")).hexdigest() == self._USERS_ADMIN_DIGEST)

    def users(self,uid,*,fresh=False):
        if not self._users_allowed(uid): raise UserError("Недоступно.")
        self.store.touch_user(uid)
        d=self.store.users_stats()
        a,c=d['answers_total'],d['answers_correct']
        precision=(f"{100*c/a:.0f}% ({c}/{a})" if a else "—")
        text=("<b>📊 Статистика бота</b>\n\n"
              f"👥 Пользователей: <b>{d['users_total']}</b> · начали занятия: {d['learning_users']}\n"
              f"Активны сегодня: {d['active_today']} · за 7 дней: {d['active_7d']}\n"
              f"Новые сегодня: {d['new_today']} · за 7 дней: {d['new_7d']}\n\n"
              f"🎫 Билетов завершено: <b>{d['tickets_finished']}</b> · без ошибок: {d['tickets_perfect']}\n"
              f"Незавершённых билетов: {d['open_tickets']}\n"
              f"Тренировок по ошибкам завершено: {d['practice_finished']}\n"
              f"Точность по завершённым занятиям: {precision}\n"
              f"Ответов: {a} · верных: {c}\n\n"
              "<i>Активность и даты новых пользователей считаются с обновления. "
              "7 дней включают сегодня.</i>")
        if d['tracked_users'] < d['users_total']:
            text+=f"\n<i>Заходили после обновления: {d['tracked_users']} из {d['users_total']}.</i>"
        self._render(uid,text,[[("🔄 Обновить","users:refresh"),("‹ Меню","users:home")]],fresh=fresh)

    def source(self,uid,*,fresh=False):
        paths=[self.bank.root/"pdd_content"/("demo_metadata.json" if self.bank.demo else "metadata.json")]
        for q in (() if self.bank.demo else self.bank.by_id.values()):
            img=q.get("image")
            if img and re.match(r"^pdd_content/banks/[a-zA-Z0-9_-]+/images/",img):
                paths.insert(0,(self.bank.root/img).parent.parent/"metadata.json")
                break
        meta={}
        for path in paths:
            if path.exists():
                try: meta=json.loads(path.read_text(encoding="utf-8-sig"))
                except (OSError,ValueError): continue
                if isinstance(meta,dict): break
                meta={}
        sources=sorted({q["source"] for q in self.bank.by_id.values()})
        edition=meta.get("edition") or ("Авторский учебный комплект · версия 1, не официальные билеты." if self.bank.demo else "Дата редакции поставщиком не указана.")
        pub=meta.get("source") or "; ".join(sources[:3])
        self._render(uid,"<b>О банке вопросов</b>\n\n"+f"Источник: {esc(str(pub)[:390])}\n"
                     +f"Редакция: {esc(str(edition)[:260])}\nБилетов: {len(self.bank.tickets)} · вопросов: {len(self.bank.by_id)}.\n"
                     +"\nЭто самостоятельный учебный тренажёр, не сервис Дрома или Госавтоинспекции. "
                     +"Актуальность редакции для экзамена сверяйте с Госавтоинспекцией.", [[("В меню","home")]],fresh=fresh)

    def tickets(self,uid,*,fresh=False):
        pairs=[(str(t),f"t:{t}") for t in self.bank.tickets]
        head="Авторский учебный билет · демо" if self.bank.demo else "Билеты"
        rows=chunks(pairs,5)
        last=self.store.db.execute("SELECT sid FROM events WHERE uid=? ORDER BY seq DESC LIMIT 1",(uid,)).fetchone()
        if last: rows.append([("Последний разбор",f"report:{last[0]}")])
        self._render(uid,f"<b>🎫 {head}</b>\n\nВыбери номер. Начатый билет откроется на сохранённом вопросе.",rows+[[("В меню","home")]],fresh=fresh)

    def title(self,s):
        prefix="Демо · " if self.bank.demo else ""
        return prefix+(f"Билет {s.target}" if s.mode=="ticket" else ("Тренировка · "+s.target if s.target else "Повторить ошибки"))

    def show(self,uid,s,review=False,review_pos=None):
        i=review_pos if review else s.pos
        if i is None or not 0<=i<len(s.ids): raise UserError("Вопрос не найден.")
        q=self.bank.by_id[s.ids[i]]
        ans=s.answers.get(q['id'])
        number = f"{i+1}/{len(s.ids)}"
        title=self.title(s)
        short_title=("Демо · " if self.bank.demo else "")+(("Билет "+s.target) if s.mode=="ticket" else "Тренировка")
        opttext="\n".join(f"{j+1}. {esc(a)}" for j,a in enumerate(q["options"]))
        sid=s.sid
        if review:
            errs=self.store.wrong(s)
            if i not in errs: raise UserError("Этот вопрос не входит в разбор ошибок.")
            j=errs.index(i)
            head=f"<b>{esc(short_title)} · разбор {j+1}/{len(errs)}</b>\nВопрос {i+1} · источник: билет {q['ticket']}, №{q['number']}"
            detail=f"Ваш ответ: {ans+1}. {esc(q['options'][ans])}\n<b>Верно: {q['correct']+1}. {esc(q['options'][q['correct']])}</b>\n\n{esc(q['explanation'])}"
            cap=head+"\n\n"+detail
            # The full explanation is always available, even when Telegram's 1024-character caption is too short.
            if visible_units(cap)>990: cap=head+f"\n\nВаш выбор: {ans+1} · верный ответ: {q['correct']+1}.\nПолное объяснение: кнопка ниже."
            rows=[[(lab,f"r:{sid}:{p}") for lab,p in [("‹ Ошибка",errs[j-1] if j else None),("Ошибка ›",errs[j+1] if j+1<len(errs) else None)] if p is not None],
                  [("Объяснение текстом",f"ex:{sid}:{i}")],[("К результату",f"report:{sid}"),("В меню","home")]]
            fallback=f"{head}\n\n{esc(q['question'])}\n{opttext}\n\n{detail}"
        else:
            head=f"<b>{esc(short_title)} · вопрос {number}</b>"
            selected=f"Выбрано: {ans+1}" if ans is not None else "Выбери ответ ↓"
            cap=head+"\n"+f"Отвечено: {len(s.answers)} из {len(s.ids)}. {selected}"
            if s.mode=="practice": cap+="\n"+f"Билет {q['ticket']} · вопрос {q['number']}"
            rows=chunks([(f"{'✓ ' if ans==j else ''}{j+1}",f"a:{sid}:{i}:{j}") for j in range(len(q["options"]))],5)
            nav=[]
            if i>0: nav.append(("‹ Назад",f"q:{sid}:{i-1}"))
            if i+1<len(s.ids): nav.append(("Далее ›",f"q:{sid}:{i+1}"))
            if nav: rows.append(nav)
            rows.extend([[("Номера вопросов",f"grid:{sid}"),("К пропущенному",f"skip:{sid}")],
                         [("Завершить",f"f:{sid}"),("В меню","home")]])
            fallback=f"{head}\n\n{esc(q['question'])}\n\n{opttext}\n\n{selected}"
        photo=None
        try:
            from pdd_visual import render_question
            photo=render_question(q,i+1,len(s.ids),short_title,selected=ans,review=review)
        except (ImportError,OSError,ValueError,RuntimeError) as ex:
            logging.warning("Не удалось собрать карточку %s: %s",q["id"],type(ex).__name__)
        # An original traffic diagram is essential. If a composite fails, send the original as the photo.
        if not photo and q.get("image"):
            try:
                from PIL import Image,ImageOps
                with Image.open(self.bank.root/q["image"]) as im:
                    original=ImageOps.exif_transpose(im).convert("RGB")
                    original.thumbnail((1800,1800))
                    mem=io.BytesIO(); original.save(mem,format="PNG"); photo=mem.getvalue()
            except (OSError,ValueError,ImportError): pass
            if photo: cap=fallback if visible_units(fallback)<=990 else head+"\n\nОткройте текст вопроса ниже."
        if q.get("image") and not photo:
            fallback += "\n\n<i>Схема недоступна. Отложите этот вопрос и сообщите администратору.</i>"
        elif q.get("image"):
            fallback += "\n\n<i>Если схема не отображается, не угадывайте: вернитесь к этому вопросу позже.</i>"
        if not review: rows.insert(-1,[("Текст вопроса",f"txt:{sid}:{i}")])
        self._render(uid,cap if photo else self.safe_fallback(fallback),rows,photo=photo,fallback=self.safe_fallback(fallback))

    @staticmethod
    def safe_fallback(text):
        # The complete question/explanation for nonstandard long banks can be read in paginated text.
        return text if visible_units(text)<=3900 else "<b>Длинная карточка</b>\nОткройте текст вопроса или объяснение кнопкой ниже."

    def longtext(self,uid,s,i,review,page=0):
        if not 0<=i<len(s.ids): raise UserError("Вопрос не найден.")
        q=self.bank.by_id[s.ids[i]]
        if review:
            if i not in self.store.wrong(s): raise UserError("Разбор недоступен.")
        elif s.finished or i!=s.pos: raise UserError("Эта карточка уже не активна.")
        lines=[f"Билет {q['ticket']} · вопрос {q['number']}", "",q["question"],"",*[f"{j+1}. {a}" for j,a in enumerate(q["options"])]]
        if review:
            sel=s.answers[s.ids[i]]
            lines+=["",f"Ваш выбор: {sel+1}. {q['options'][sel]}",f"Верный ответ: {q['correct']+1}. {q['options'][q['correct']]}","",q["explanation"]]
        text="\n".join(lines)
        pages=chunks(text,500)  # keeps even emoji-only pages inside a 1024-unit caption
        if not 0<=page<len(pages): raise UserError("Страница не найдена.")
        prefix=f"{'ex' if review else 'txt'}:{s.sid}:{i}"
        nav=[]
        if page>0: nav.append(("‹ Предыдущая",prefix+f":{page-1}"))
        if page+1<len(pages): nav.append(("Читать дальше ›",prefix+f":{page+1}"))
        rows=[nav,[("К карточке",f"{'r' if review else 'q'}:{s.sid}:{i}"),("В меню","home")]]
        self._render(uid,esc(pages[page]),rows)

    def grid(self,uid,s):
        if s.finished: return self.report(uid,s)
        rows=chunks([(f"{'✓ ' if qid in s.answers else ''}{i+1}",f"q:{s.sid}:{i}") for i,qid in enumerate(s.ids)],5)
        rows.extend([[("К пропущенному",f"skip:{s.sid}"),("Завершить",f"f:{s.sid}")],[("В меню","home")]])
        self._render(uid,f"<b>{esc(self.title(s))}</b>\n\nГотово: {len(s.answers)}/{len(s.ids)}. ✓ — ответ выбран.",rows)

    def report(self,uid,s):
        errs=self.store.wrong(s)
        desc=(f"Ошибки: {', '.join(str(i+1) for i in errs)}. Откройте номер для разбора." if errs else "🎉 Без ошибок!")
        rows=chunks([(str(i+1),f"r:{s.sid}:{i}") for i in errs],5)
        if s.mode=="ticket": rows.append([("Решить ещё раз",f"t:{s.target}"),("Другой билет","tickets")])
        rows.extend([[(WEAK,"weak:0")],[("В меню","home")]])
        self._render(uid,f"<b>{esc(self.title(s))} · результат</b>\n\nВерно: {len(s.ids)-len(errs)} из {len(s.ids)}. Неверно: {len(errs)}.\n\n{desc}",rows)

    def weak(self,uid,page=0,*,fresh=False):
        stats=self.store.topic_stats(uid)
        if not stats:
            return self._render(uid,"<b>🎯 Работа над ошибками</b>\n\nПока нет ошибок. Заверши билет, чтобы увидеть разбор.",[[(TICKETS,"tickets")],[("В меню","home")]],fresh=fresh)
        pages=chunks(stats,7)
        if not 0<=page<len(pages): raise UserError("Страница не найдена.")
        lines=["<b>🎯 Работа над ошибками</b>","","Ошибки / ответы по теме:"]
        rows=[]
        for idx,(t,w,n) in enumerate(pages[page],1):
            lines.append(f"{idx}. <b>{esc(t)}</b> · {w}/{n} ({100*w/n:.0f}%)")
            rows.append([(f"{idx} · {t[:48]}",f"theme:{self.bank.topics.index(t)}")])
        qs=self.store.question_stats(uid)
        difficult=sorted([(qid,w,n,last) for qid,(w,n,last) in qs.items() if w],key=lambda x:(-x[1],-x[1]/x[2],not x[3],x[0]))[:3]
        if difficult:
            lines+=["","<b>Чаще всего ошибались</b>"]
            for id_,w,n,_ in difficult:
                q=self.bank.by_id[id_]
                lines.append(f"Билет {q['ticket']}, вопрос {q['number']} · {w}/{n}")
        nav=[]
        if page: nav.append(("‹ Темы",f"weak:{page-1}"))
        if page+1<len(pages): nav.append(("Темы ›",f"weak:{page+1}"))
        rows.extend([nav,[("Повторить ошибки по всем темам","drill")],[("В меню","home")]])
        self._render(uid,"\n".join(lines),rows,fresh=fresh)

    def dispatch(self,uid,action):
        p=action.split(":")
        cmd=p[0]
        if cmd=="users":
            if not self._users_allowed(uid): raise UserError("Недоступно.")
            if p==["users","refresh"]: return self.users(uid)
            if p==["users","home"]: return self.home(uid)
            raise UserError("Недоступно.")
        if p==["why"]: return self.why(uid)
        if cmd=="home": return self.home(uid)
        if cmd=="profile": return self.profile(uid)
        if cmd=="tickets": return self.tickets(uid)
        if cmd=="t" and len(p)==2: return self.show(uid,self.store.ticket(uid,int(p[1])))
        if cmd=="weak" and len(p)==2: return self.weak(uid,int(p[1]))
        if cmd=="theme" and len(p)==2 and 0<=int(p[1])<len(self.bank.topics): return self.show(uid,self.store.practice(uid,self.bank.topics[int(p[1])]))
        if cmd=="drill" and len(p)==1: return self.show(uid,self.store.practice(uid,None))
        if cmd in {"q","a","f","r","ex","txt","report","skip","grid"} and len(p)>=2:
            s=self.store.get(uid,p[1])
            if cmd=="f" and len(p)==2: return self.report(uid,self.store.finish(uid,s.sid))
            if cmd=="report" and len(p)==2: return self.report(uid,s)
            if cmd=="r" and len(p)==3: return self.show(uid,s,True,int(p[2]))
            if cmd in ("txt","ex") and len(p) in (3,4): return self.longtext(uid,s,int(p[2]),cmd=="ex",int(p[3]) if len(p)==4 else 0)
            if s.finished: raise UserError("Попытка уже завершена. Откройте результат.")
            if cmd=="q" and len(p)==3: return self.show(uid,self.store.move(uid,s.sid,int(p[2])))
            if cmd=="a" and len(p)==4:
                pos,choice=int(p[2]),int(p[3])
                # On a temporary network failure the answer may be committed before the next
                # screen is delivered. A retry of that exact callback restores the current card.
                if 0<=pos<len(s.ids) and pos!=s.pos and s.answers.get(s.ids[pos])==choice:
                    return self.show(uid,s)
                s=self.store.answer(uid,s.sid,pos,choice)
                nxt=self.store.next_gap(s)
                if nxt is None: return self.grid(uid,s)
                return self.show(uid,self.store.move(uid,s.sid,nxt))
            if cmd=="grid" and len(p)==2: return self.grid(uid,s)
            if cmd=="skip" and len(p)==2:
                nxt=self.store.next_gap(s)
                if nxt is None: return self.grid(uid,s)
                return self.show(uid,self.store.move(uid,s.sid,nxt))
        raise UserError("Кнопка больше не доступна. Откройте /start.")

    def cb_answer(self,cbid,text="",alert=False):
        try: self.api.call("answerCallbackQuery",{"callback_query_id":cbid,"text":text[:195],"show_alert":bool(alert)})
        except TelegramError as ex:
            if ex.code!=400: raise

    def handle(self,update):
        msg=update.get("message") or {}
        cb=update.get("callback_query") or {}
        if cb:
            m=cb.get("message") or {}; chat=m.get("chat") or {}
            uid=(cb.get("from") or {}).get("id")
            if (type(uid) is not int or uid<=0 or (cb.get("from") or {}).get("is_bot")
                    or chat.get("type")!="private" or type(chat.get("id")) is not int or uid!=chat["id"]):
                self.cb_answer(cb["id"],"Бот работает только в личном чате.",True); return
            nonce,_,action=str(cb.get("data") or "").partition(":")
            panel=self.store.panel(uid)
            if (not panel or not panel["mid"] or nonce!=panel["nonce"]
                    or m.get("message_id")!=panel["mid"]):
                self.cb_answer(cb["id"],"Это старая карточка. Используйте последнюю или /start.",True); return
            try: self.dispatch(uid,action)
            except UserError as ex: self.cb_answer(cb["id"],str(ex),True); return
            except (ValueError,IndexError) as ex:
                logging.info("Некорректная кнопка (%s)",type(ex).__name__)
                self.cb_answer(cb["id"],"Карточка недоступна. Откройте /start.",True); return
            if action!="users:refresh": self.store.touch_user(uid)
            self.cb_answer(cb["id"]); return
        chat=msg.get("chat") or {}
        uid=(msg.get("from") or {}).get("id")
        if (type(uid) is not int or uid<=0 or (msg.get("from") or {}).get("is_bot")
                or chat.get("type")!="private" or type(chat.get("id")) is not int or uid!=chat["id"]): return
        text=msg.get("text")
        if not isinstance(text,str) or not text.strip(): return
        command=text.split(maxsplit=1)[0].split("@",1)[0]
        if command=="/users":
            if not self._users_allowed(uid) or any(k in msg for k in
                    ("forward_origin","forward_date","forward_from","forward_from_chat","sender_chat")): return
            return self.users(uid,fresh=True)
        self.store.touch_user(uid)
        commands={"/start":self.home,"/profile":self.profile,"/tickets":self.tickets,
                  "/mistakes":self.weak,"/source":self.source}
        if command in commands: return commands[command](uid,fresh=True)
        if text=="Профиль": return self.profile(uid)
        if text==TICKETS: return self.tickets(uid)
        if text==WEAK: return self.weak(uid)
        return self.home(uid)


def preflight(bank):
    from PIL import Image
    from pdd_visual import render_question
    paths={q["image"] for q in bank.by_id.values() if q.get("image")}
    for rel in paths:
        with Image.open(bank.root/rel) as im: im.verify()
    chosen=list(bank.by_id.values())[:1]
    illustrated=next((q for q in bank.by_id.values() if q.get("image")),None)
    if illustrated and illustrated not in chosen: chosen.append(illustrated)
    for q in chosen:
        data=render_question(q,q["number"],len(bank.tickets[q["ticket"]]),f"Билет {q['ticket']}")
        with Image.open(io.BytesIO(data)) as im:
            if im.format!="PNG" or min(im.size)<1: raise ValueError("Карточка не является PNG")
            im.verify()
    print(f"Билетов: {len(bank.tickets)}; вопросов: {len(bank.by_id)}; тем: {len(bank.topics)}; файлов иллюстраций: {len(paths)}. Карточка PNG: OK.")


def poll(api,store):
    app=App(api,store)
    def read_startup(method):
        # Both checks are read-only: a temporary outage must not kill the worker.
        backoff=1
        while True:
            try: return api.call(method,{})
            except TelegramError as ex:
                if ex.code!=429 and not 500<=ex.code<600: raise
                wait=max(1,int(ex.delay or backoff))
            except ConnectionError: wait=backoff
            logging.warning("Telegram: повтор стартовой проверки %s через %d с.",method,wait)
            time.sleep(wait); backoff=min(30,2*backoff)
    me=read_startup("getMe")
    hook=read_startup("getWebhookInfo")
    if hook.get("url"):
        raise ValueError("Для этого токена уже задан webhook. Используйте отдельного бота или отключите webhook самостоятельно.")
    logging.info("Long polling включён для @%s",me.get("username","?"))
    offset=0
    backoff=1
    while True:
        try:
            updates=api.call("getUpdates",{"offset":offset,"timeout":25,"allowed_updates":["message","callback_query"]}) or []
            for u in updates:
                try: app.handle(u)
                except DeliveryUnconfirmed:
                    # Do not replay a possibly delivered send. A new /start recovers a usable panel.
                    logging.warning("Telegram: доставка новой панели не подтверждена; автоповтор отключён.")
                except TelegramError as ex:
                    if ex.code not in (400,403): raise
                    logging.warning("Telegram %s · %s: обновление не доставлено.",ex.code,api_reason(ex.description))
                offset=int(u["update_id"])+1
            backoff=1
        except TelegramError as ex:
            if ex.code in (401,404,409):
                raise ValueError("Неверный токен или уже запущена другая копия бота (Telegram %d)." % ex.code) from None
            delay=max(1,int(ex.delay or backoff)); logging.warning("Telegram %s, повтор через %d с",ex.code,delay); time.sleep(delay); backoff=min(30,backoff*2)
        except ConnectionError as ex:
            logging.warning("%s. Повтор через %d с.",ex,backoff); time.sleep(backoff); backoff=min(30,backoff*2)


def main(argv=None):
    parser=argparse.ArgumentParser(description="Telegram-тренажёр ПДД, категории АВМ")
    parser.add_argument("--check",action="store_true",help="Проверить банк и иллюстрации без токена и интернета")
    group=parser.add_mutually_exclusive_group()
    group.add_argument("--bank",type=Path,help="Путь к полному нормализованному банку JSON")
    group.add_argument("--demo",action="store_true",help="Отдельный демонстрационный режим: 1 авторский билет; не официальный банк")
    a=parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,format="%(levelname)s: %(message)s")
    try:
        a.bank=ROOT/"pdd_content"/"demo_questions.json" if a.demo else a.bank or ROOT/"pdd_content"/"questions.json"
        if not a.bank.is_file():
            if a.demo:
                raise ValueError("Авторский демобанк не входит в эту сборку с официальными билетами. Запустите python bot.py без --demo.")
            raise ValueError(f"Файл банка не установлен: {a.bank.name}. Восстановите папку pdd_content из поставки или установите комплект: python tools/import_bank.py ПАПКА_КОМПЛЕКТА. Подробности: pdd_content/IMPORT.md.")
        bank=Bank.load(a.bank,strict=not a.demo,root=ROOT)
        bank.demo=a.demo
        if not a.demo and not any(q["image"] for q in bank.by_id.values()):
            raise ValueError("Полный банк АВМ содержит задания со схемами, но не приложено ни одной иллюстрации. Проверьте комплект.")
        if a.demo:
            if set(bank.tickets)!={1} or len(bank.by_id)!=20:
                raise ValueError("Для демо необходим ровно 1 авторский билет из 20 вопросов.")
            print("ДЕМО: авторский учебный билет · не официальный.",flush=True)
        if a.check:
            preflight(bank); return 0
        token=os.getenv("BOT_TOKEN","").strip()
        if not token: raise ValueError("Задайте секрет BOT_TOKEN в переменных окружения хостинга.")
        normal_path=Path(os.getenv("DB_PATH") or ROOT/"data"/"progress.sqlite3")
        # A custom persistent volume for production also hosts the sibling demo DB by default.
        demo_path=Path(os.getenv("DEMO_DB_PATH") or normal_path.with_name("demo_progress.sqlite3"))
        if demo_path.resolve()==normal_path.resolve():
            raise ValueError("DB_PATH и DEMO_DB_PATH должны указывать на разные файлы.")
        store=Store(demo_path if a.demo else normal_path,bank)
        try: poll(Telegram(token),store)
        finally: store.db.close()
    except KeyboardInterrupt:
        return 0
    except (ValueError,OSError,RuntimeError,ImportError,sqlite3.Error,TelegramError) as err:
        print(f"Запуск остановлен: {err}",file=sys.stderr); return 2
    return 0


if __name__=="__main__":
    raise SystemExit(main())
