"""Offline regression tests. Run: python -m unittest -v test_bot

Flow fixtures are deliberately synthetic: none of their strings are study
material. ShippedBank tests inspect the actual packaged data, not the fixture.
No test uses a credential, starts polling or communicates with Telegram.
"""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from email import policy
from email.parser import BytesParser
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parent
BANK_FILE = ROOT / "pdd_content" / "questions.json"


def rows_fixture():
    return [
        {"id": f"t{t:02}q{n:02}", "ticket": t, "number": n,
         "question": f"QA: учебная фикстура {t}.{n}, какой код отмечен?",
         "options": [f"QA {x}:{t}:{n}" for x in "ABC"],
         "correct": n % 3, "topics": ["Тема QA A" if n % 2 else "Тема QA B"],
         "explanation": f"QA-разбор-ключ-{t}-{n}. Служебная строка для проверки.",
         "image": None, "source": "https://example.invalid/qa-fixture"}
        for t in range(1, 41) for n in range(1, 21)
    ]


def as_rows(data):
    return data["questions"] if isinstance(data, dict) else data


class ShippedBank(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BANK_FILE.exists():
            raise unittest.SkipTest("Полный банк не установлен: проверка реальных билетов не выполнена.")
        cls.rows = as_rows(json.loads(BANK_FILE.read_text(encoding="utf-8-sig")))

    def test_exact_grid_and_identity(self):
        self.assertEqual(len(self.rows), 800)
        self.assertEqual(len({q["id"] for q in self.rows}), 800)
        self.assertEqual({(q["ticket"], q["number"]) for q in self.rows},
                         {(t,n) for t in range(1,41) for n in range(1,21)})
        for q in self.rows:
            self.assertEqual(q["id"], f"t{q['ticket']:02}q{q['number']:02}")

    def test_answers_topics_sources(self):
        for q in self.rows:
            with self.subTest(id=q["id"]):
                for key in ("question", "explanation", "source"):
                    self.assertIsInstance(q[key], str)
                    self.assertTrue(q[key].strip())
                self.assertIsInstance(q["topics"], list)
                self.assertGreater(len(q["topics"]), 0)
                self.assertTrue(all(isinstance(x, str) and x.strip() for x in q["topics"]))
                self.assertGreaterEqual(len(q["options"]), 2)
                self.assertTrue(all(isinstance(x,str) and x.strip() for x in q["options"]))
                self.assertIs(type(q["correct"]), int)
                self.assertIn(q["correct"], range(len(q["options"])))
                self.assertNotEqual(q["source"], "https://example.invalid/qa-fixture")

    def test_referenced_images_decode(self):
        paths = {q["image"] for q in self.rows if q.get("image")}
        self.assertTrue(paths, "Полноценный банк ПДД должен содержать иллюстрации.")
        for path in paths:
            with self.subTest(path=path):
                self.assertFalse(Path(path).is_absolute())
                full = (ROOT / path).resolve()
                self.assertTrue(full.is_relative_to(ROOT))
                with Image.open(full) as im:
                    self.assertGreater(min(im.size), 0)
                    im.load()

    def test_package_load_and_all_ticket_indices(self):
        from bot import Bank
        bank = Bank.load(BANK_FILE, root=ROOT)
        for t in range(1, 41):
            self.assertEqual(bank.tickets[t], [f"t{t:02}q{n:02}" for n in range(1,21)])


class TestsWithStore(unittest.TestCase):
    def setUp(self):
        from bot import Bank, Store
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "qa.sqlite3"
        self.bank = Bank(rows_fixture(), root=ROOT)
        self.s = Store(self.db, self.bank)
        self.addCleanup(self.s.db.close)

    def accept(self, uid, session, pos, is_wrong=False):
        row = self.bank.by_id[session.ids[pos]]
        answer = (row["correct"] + int(is_wrong)) % len(row["options"])
        self.s.move(uid, session.sid, pos)
        self.s.answer(uid, session.sid, pos, answer)
        return answer

    def complete(self, uid=100, ticket=1, wrong=()):
        ses = self.s.ticket(uid, ticket)
        for i in range(len(ses.ids)):
            self.accept(uid, ses, i, i in wrong)
        self.s.finish(uid, ses.sid)
        return self.s.get(uid, ses.sid)

    def test_select_every_ticket(self):
        for t in range(1,41):
            ses = self.s.ticket(100,t)
            self.assertEqual(ses.ids, self.bank.tickets[t])
            self.assertEqual(len(ses.ids),20)

    def test_defer_jump_resume_revise_and_finish_gate(self):
        ses = self.s.ticket(100, 1)
        self.s.move(100, ses.sid, 19)
        self.accept(100,ses,19,True)
        for i in range(18):
            self.accept(100, ses, i)
        with self.assertRaises(ValueError):
            self.s.finish(100,ses.sid)
        self.assertFalse(self.s.get(100,ses.sid).finished)
        self.assertEqual(len(self.s.get(100,ses.sid).answers),19)
        self.accept(100, ses, 19, False)
        self.accept(100, ses, 18)
        self.s.finish(100, ses.sid)
        done = self.s.get(100,ses.sid)
        self.assertTrue(done.finished)
        self.assertEqual(self.s.wrong(done), [])

    def test_drafts_do_not_influence_error_statistics(self):
        ses = self.s.ticket(100,2)
        self.accept(100,ses,5,True)
        self.assertEqual(self.s.question_stats(100), {})

    def test_result_uses_revised_answer(self):
        ses = self.s.ticket(100,2)
        self.accept(100,ses,0,True)
        for i in range(20):
            self.accept(100,ses,i,i in (2,7))
        self.s.finish(100,ses.sid)
        done = self.s.get(100,ses.sid)
        self.assertEqual(list(self.s.wrong(done)), [2,7])
        stats = self.s.question_stats(100)
        self.assertEqual(tuple(stats[ses.ids[0]])[:2],(0,1))
        self.assertEqual(tuple(stats[ses.ids[2]])[:2],(1,1))

    def test_double_finish_cannot_double_count(self):
        done = self.complete(wrong=(0,))
        before = self.s.question_stats(100)
        try:
            self.s.finish(100, done.sid)
        except ValueError:
            pass
        self.assertEqual(self.s.question_stats(100),before)
        with self.assertRaises(ValueError):
            self.s.answer(100,done.sid,0,self.bank.by_id[done.ids[0]]["correct"])

    def test_restore_draft_after_new_connection(self):
        from bot import Store
        ses = self.s.ticket(100,8)
        answer = self.accept(100,ses,10)
        self.s.move(100,ses.sid,4)
        after = Store(self.db, self.bank)
        self.addCleanup(after.db.close)
        resumed = after.ticket(100,8)
        self.assertEqual(resumed.sid,ses.sid)
        self.assertEqual(resumed.pos,4)
        self.assertEqual(resumed.answers,{ses.ids[10]:answer})

    def test_foreign_session_cannot_read_or_change_owner_answers(self):
        ses = self.s.ticket(100,4)
        for method,args in [(self.s.get,()),(self.s.answer,(0,0)),(self.s.move,(1,)),
                            (self.s.finish,())]:
            with self.subTest(method=method.__name__), self.assertRaises(ValueError):
                method(101,ses.sid,*args)
        self.assertEqual(self.s.get(100,ses.sid).answers,{})
        self.assertEqual(self.s.question_stats(101),{})

    def test_ranking_and_topic_practice_follow_individual_errors(self):
        self.complete(wrong=(0,2,4,1))
        self.complete(wrong=(0,2))
        topics = self.s.topic_stats(100)
        self.assertEqual([(t,w) for t,w,_ in topics if w],
                         [("Тема QA A",5),("Тема QA B",1)])
        drill = self.s.practice(100,"Тема QA A")
        self.assertTrue(drill.ids)
        self.assertEqual(len(drill.ids),len(set(drill.ids)))
        self.assertTrue(all("Тема QA A" in self.bank.by_id[q]["topics"] for q in drill.ids))
        self.assertEqual(self.s.question_stats(101),{})
        self.assertEqual(self.s.question_stats(100)["t01q01"][:2],(2,2))
        self.assertIn("t01q01",self.s.practice(100,None).ids)


class RenderedCard(unittest.TestCase):
    def setUp(self):
        from pdd_visual import render_question
        self.render = render_question
        self.q = rows_fixture()[0]
        self.args = (1,20,"Билет 01")

    def test_solve_image_cannot_leak_key_or_explanation(self):
        changed = dict(self.q, correct=(self.q["correct"]+1)%3, explanation="другой разбор")
        for selected in (None,0,1,2):
            self.assertEqual(self.render(self.q,*self.args,selected=selected),
                             self.render(changed,*self.args,selected=selected))

    def test_review_marks_correct_wrong_and_preserves_choice_text(self):
        p = self.render(self.q,*self.args,selected=0,review=True)
        changed = dict(self.q, correct=0)
        self.assertNotEqual(p, self.render(changed,*self.args,selected=0,review=True))
        self.assertNotEqual(p, self.render(self.q,*self.args,selected=0,review=False))
        q = dict(self.q)
        for i in range(len(self.q["options"])):
            opts=list(self.q["options"]); opts[i] += " иной вариант"
            q["options"]=opts
            self.assertNotEqual(p,self.render(q,*self.args,selected=0,review=True))

    def test_original_diagram_all_four_corners_and_aspect_ratio(self):
        from PIL import ImageDraw
        import pdd_visual
        # Pixels of all four corners must be visible and in their original order.
        colors = [(199,0,175),(30,214,99),(0,173,201),(179,144,6)]
        with tempfile.TemporaryDirectory() as tmp:
            im = Image.new("RGB",(300,120),"white")
            d = ImageDraw.Draw(im)
            for box,c in zip([(0,0,29,25),(270,0,299,25),(0,94,29,119),(270,94,299,119)],colors):
                d.rectangle(box,fill=c)
            im.save(Path(tmp)/"source.png")
            with patch.object(pdd_visual,"ROOT",Path(tmp)):
                png=self.render(dict(self.q,image="source.png"),*self.args)
            with Image.open(io.BytesIO(png)) as card:
                self.assertEqual(card.format,"PNG")
                self.assertLessEqual(len(png),10_000_000)
                self.assertLessEqual(sum(card.size),10000)
                self.assertLessEqual(max(card.size)/min(card.size),20)
                # Search for an interior sample of each source color.
                small=card.convert("RGB").resize((card.width//3,card.height//3),Image.Resampling.NEAREST)
                coords=[]
                for c in colors:
                    px=list(small.get_flattened_data() if hasattr(small,"get_flattened_data") else small.getdata())
                    self.assertIn(c,px)
                    i=px.index(c); coords.append((i%small.width,i//small.width))
                tl,tr,bl,br=coords
                self.assertLess(tl[0],tr[0]); self.assertLess(bl[0],br[0])
                self.assertLess(tl[1],bl[1]); self.assertLess(tr[1],br[1])
                self.assertAlmostEqual((tr[0]-tl[0])/(bl[1]-tl[1]),270/94,delta=.12)


class TelegramDouble:
    """Mock Bot API transport; no JSON, file bytes or tokens leave this process."""
    def __init__(self):
        self.calls=[]
        self.mid=0
        self.last={}  # chat -> (method, JSON-like params, photograph, message id)

    def call(self,method,params,photo=None):
        p=dict(params)
        if isinstance(p.get("reply_markup"),str):
            p["reply_markup"]=json.loads(p["reply_markup"])
        self.calls.append((method,p,photo))
        if method in ("sendMessage","sendPhoto","editMessageCaption","editMessageText","editMessageMedia","editMessageReplyMarkup"):
            if method.startswith("send"):
                self.mid+=1
                mid=self.mid
            else:
                mid=p["message_id"]
            self.last[p["chat_id"]]=(method,p,photo,mid)
            return {"message_id":mid,"chat":{"type":"private","id":p["chat_id"]}}
        return True

    def labels(self,uid):
        markup=self.last[uid][1]["reply_markup"]
        return [b for row in markup.get("inline_keyboard",[]) for b in row]

    def buttons(self,uid):
        return {b["callback_data"].split(":",1)[1]:b["callback_data"]
                for b in self.labels(uid) if "callback_data" in b}


class TelegramFlow(unittest.TestCase):
    def setUp(self):
        import bot
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = bot.Store(Path(self.tmp.name)/"db.sqlite", bot.Bank(rows_fixture()))
        self.addCleanup(self.store.db.close)
        self.api = TelegramDouble()
        self.ui = bot.App(self.api,self.store)
        self.uid=12345
        self.seq=0

    def start(self):
        self.seq+=1
        self.ui.handle({"update_id":self.seq,"message":{"message_id":1000+self.seq,
                        "from":{"id":self.uid,"is_bot":False},"chat":{"id":self.uid,"type":"private"},
                        "text":"/start"}})

    def raw(self,uid,data,mid):
        self.seq+=1
        self.ui.handle({"update_id":self.seq,"callback_query":{"id":str(self.seq),"from":{"id":uid,"is_bot":False},
                        "data":data,"message":{"message_id":mid,"chat":{"id":uid,"type":"private"}}}})

    def click(self,action):
        buttons=self.api.buttons(self.uid)
        self.assertIn(action,buttons,f"Нет действия {action!r} среди {list(buttons)}")
        self.raw(self.uid,buttons[action],self.api.last[self.uid][3])

    def click_prefix(self,pfx):
        actions=[b for b in self.api.buttons(self.uid) if b.startswith(pfx)]
        self.assertTrue(actions, f"Нет кнопки с префиксом {pfx}")
        self.click(actions[0])

    def open_ticket(self,t=1):
        self.start(); self.click("tickets"); self.click(f"t:{t}")
        return self.store.ticket(self.uid,t)

    def test_two_main_buttons_and_40_ticket_choices(self):
        self.start()
        self.assertEqual(len(self.api.labels(self.uid)),2)
        self.assertTrue(any("билет" in b["text"].lower() for b in self.api.labels(self.uid)))
        self.click("tickets")
        self.assertEqual({int(x[2:]) for x in self.api.buttons(self.uid) if x.startswith("t:")},set(range(1,41)))

    def test_empty_weak_section_guides_beginner(self):
        self.start(); self.click_prefix("weak")
        words=self.api.last[self.uid][1].get("text","").lower()
        self.assertIn("билет",words)
        self.assertEqual(self.store.question_stats(self.uid),{})

    def test_stale_and_duplicate_callbacks_do_not_change_next_answer(self):
        ses=self.open_ticket()
        action=f"a:{ses.sid}:0:0"; data=self.api.buttons(self.uid)[action]
        mid=self.api.last[self.uid][3]
        self.raw(self.uid,data,mid)
        saved=self.store.get(self.uid,ses.sid)
        self.assertEqual(saved.answers,{ses.ids[0]:0})
        self.raw(self.uid,data,mid)
        self.assertEqual(self.store.get(self.uid,ses.sid).answers,saved.answers)
        self.raw(self.uid+1,data,mid)
        self.assertEqual(self.store.get(self.uid,ses.sid).answers,saved.answers)
        self.assertEqual(self.store.question_stats(self.uid+1),{})

    def test_gate_skip_grid_jump_and_no_early_explanation(self):
        ses=self.open_ticket()
        self.assertIn(self.api.last[self.uid][0],("sendPhoto","editMessageMedia"))
        self.assertIsInstance(self.api.last[self.uid][2],bytes)
        self.click(f"skip:{ses.sid}")
        self.assertEqual(self.store.get(self.uid,ses.sid).pos,1)
        self.click(f"grid:{ses.sid}")
        self.click(f"q:{ses.sid}:19")
        self.assertEqual(self.store.get(self.uid,ses.sid).pos,19)
        self.click(f"a:{ses.sid}:19:0")
        # A visible finish control may be suppressed while unanswered; if present it must not finish.
        act=f"f:{ses.sid}"
        if act in self.api.buttons(self.uid):
            self.click(act)
        self.assertFalse(self.store.get(self.uid,ses.sid).finished)
        self.assertNotIn("QA-разбор-ключ",str([(m,p) for m,p,_ in self.api.calls]))

    def test_solve_twenty_result_and_explanation_for_wrong_number_only(self):
        ses=self.open_ticket()
        for i,qid in enumerate(ses.ids):
            pos=self.store.get(self.uid,ses.sid).pos
            if pos!=i:
                if f"q:{ses.sid}:{i}" not in self.api.buttons(self.uid):
                    self.click(f"grid:{ses.sid}")
                self.click(f"q:{ses.sid}:{i}")
            row=self.store.bank.by_id[qid]
            self.click(f"a:{ses.sid}:{i}:{(row['correct']+int(i==6))%len(row['options'])}")
        self.assertNotIn("QA-разбор-ключ",str([(m,p) for m,p,_ in self.api.calls]))
        self.click(f"f:{ses.sid}")
        done=self.store.get(self.uid,ses.sid)
        self.assertTrue(done.finished)
        self.assertEqual(self.store.wrong(done),[6])
        self.assertIn(f"r:{ses.sid}:6",self.api.buttons(self.uid))
        self.click(f"r:{ses.sid}:6")
        row=self.store.bank.by_id[ses.ids[6]]
        transcript=str([(m,p) for m,p,_ in self.api.calls])
        self.assertIn(row["explanation"],transcript)
        self.assertIn(row["options"][row["correct"]],transcript)


    def test_partial_resume_from_home_and_separate_topic_training(self):
        ses=self.open_ticket(5)
        self.click(f"a:{ses.sid}:0:0")
        self.click("home"); self.click("tickets"); self.click("t:5")
        resumed=self.store.ticket(self.uid,5)
        self.assertEqual(resumed.sid,ses.sid)
        self.assertIn(ses.ids[0],resumed.answers)
        # Seed recorded results through the same Store used by the UI.
        for pos,qid in enumerate(resumed.ids):
            self.store.move(self.uid,ses.sid,pos)
            q=self.store.bank.by_id[qid]
            self.store.answer(self.uid,ses.sid,pos,(q["correct"]+int(pos in (4,8)))%len(q["options"]))
        self.store.finish(self.uid,ses.sid)
        self.start(); self.click_prefix("weak")
        words=self.api.last[self.uid][1].get("text","")
        self.assertIn("Тема QA A",words); self.assertIn("2/10",words)
        self.click_prefix("theme:")
        topic=self.store.practice(self.uid,"Тема QA A")
        self.assertTrue(topic.ids)
        self.assertIn(topic.ids[0],(resumed.ids[4],resumed.ids[8]))
        self.assertTrue(all("Тема QA A" in self.store.bank.by_id[q]["topics"] for q in topic.ids))

    def test_reject_review_until_finish_even_with_current_panel(self):
        import bot
        ses=self.open_ticket()
        with self.assertRaises(bot.UserError):
            self.ui.show(self.uid,ses,review=True,review_pos=0)
        with self.assertRaises(bot.UserError):
            self.ui.longtext(self.uid,ses,0,review=True)
        self.click(f"txt:{ses.sid}:0")
        text=self.api.last[self.uid][1]["text"]
        row=self.store.bank.by_id[ses.ids[0]]
        self.assertIn(row["question"],text)
        self.assertTrue(all(option in text for option in row["options"]))
        self.assertNotIn(row["explanation"],text)


class WireFormat(unittest.TestCase):
    def test_sendphoto_and_edit_multipart(self):
        from bot import Telegram
        # Not a real bot credential: all network calls are patched.
        api=Telegram("0:local_test")
        photo=b"\x89PNG\r\n\x1a\n\x00\x01\xff\xfa"
        for method,expected in [("sendPhoto","photo"),("editMessageMedia","picture")]:
            params={"chat_id":123,"reply_markup":{"inline_keyboard":[[{"text":"Дальше","callback_data":"test"}]]}}
            if method=="editMessageMedia":
                params.update(message_id=7,media={"type":"photo","media":"attach://picture","caption":"Изменённый вопрос"})
            response=io.BytesIO(b'{"ok":true,"result":{"message_id":7}}')
            with patch("urllib.request.urlopen",return_value=response) as http:
                self.assertEqual(api.call(method,params,photo),{"message_id":7})
            req=http.call_args.args[0]
            hdr=("Content-Type: "+req.get_header("Content-type")+"\r\nMIME-Version: 1.0\r\n\r\n").encode()
            mime=BytesParser(policy=policy.default).parsebytes(hdr+req.data)
            fields={part.get_param("name",header="Content-Disposition"):part for part in mime.iter_parts()}
            self.assertEqual(fields[expected].get_payload(decode=True),photo)
            self.assertEqual(fields[expected].get_content_type(),"image/png")
            self.assertEqual(json.loads(fields["reply_markup"].get_payload(decode=True)),params["reply_markup"])
            if method=="editMessageMedia":
                self.assertEqual(json.loads(fields["media"].get_payload(decode=True))["media"],"attach://"+expected)


class DataVersions(unittest.TestCase):
    def test_reimport_identical_assets_under_new_paths_preserves_db(self):
        from bot import Bank, Store
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); row=rows_fixture()[0]
            paths=[root/"version-a.png",root/"version-b.png"]
            for path in paths:
                Image.new("RGB",(25,25),"orange").save(path)
            a,b=[Bank([dict(row,image=p.name)],strict=False,root=root) for p in paths]
            self.assertEqual(a.digest,b.digest)
            Image.new("RGB",(25,25),"purple").save(paths[1])
            changed=Bank([dict(row,image=paths[1].name)],strict=False,root=root)
            self.assertNotEqual(a.digest,changed.digest)
            db=root/"progress.sqlite"; first=Store(db,a)
            sid=first.ticket(42,1).sid; first.db.close()
            second=Store(db,b)
            self.assertEqual(second.ticket(42,1).sid,sid); second.db.close()


class AuthorDemo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import bot
        cls.path=ROOT/"pdd_content"/"demo_questions.json"
        if not cls.path.is_file():
            raise unittest.SkipTest("Отдельный авторский демо-билет отсутствует.")
        cls.bank=bot.Bank.load(cls.path,strict=False,root=ROOT)
        cls.bank.demo=True

    def test_demo_card_bank_and_diagrams(self):
        from pdd_visual import render_question
        self.assertEqual(list(self.bank.tickets),[1])
        self.assertEqual(len(self.bank.by_id),20)
        self.assertTrue(any(q["image"] for q in self.bank.by_id.values()))
        for i,qid in enumerate(self.bank.tickets[1],1):
            q=self.bank.by_id[qid]
            self.assertEqual(i,q["number"])
            self.assertIn(q["correct"], range(len(q["options"])))
            self.assertEqual(len(set(q["options"])),len(q["options"]))
            self.assertNotEqual(q["source"],"https://example.invalid/qa-fixture")
            with Image.open(io.BytesIO(render_question(q,i,20,"Демо"))) as im:
                self.assertEqual(im.format,"PNG"); self.assertLessEqual(sum(im.size),10000)
                im.verify()

    def test_source_disclosure_and_single_choice(self):
        import bot
        store=bot.Store(":memory:",self.bank)
        self.addCleanup(store.db.close)
        api=TelegramDouble(); ui=bot.App(api,store)
        for text,expected in [("/start",("демо","авторский","не официаль")),
                              ("/source",("источник","редакция","20")),
                              ("/tickets",("демо",))]:
            msg={"from":{"id":9},"chat":{"id":9,"type":"private"},"message_id":111,"text":text}
            ui.handle({"update_id":111,"message":msg})
            body=api.last[9][1]["text"].lower()
            for word in expected: self.assertIn(word,body)
        self.assertEqual({a for a in api.buttons(9) if a.startswith("t:")},{"t:1"})

    def test_cli_separates_demo_progress_from_production(self):
        from bot import main
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); prod=root/"prod.sqlite"; demo=root/"demo.sqlite"
            with patch.dict(os.environ,{"DB_PATH":str(prod),"DEMO_DB_PATH":str(demo),"BOT_TOKEN":"0:local_test"}):
                # Stop before even getMe: network never runs.
                with patch("bot.poll") as polled:
                    self.assertEqual(main(["--demo"]),0)
                self.assertTrue(polled.called); self.assertTrue(demo.is_file()); self.assertFalse(prod.exists())

    def test_demo_cannot_be_mistaken_for_full_bank(self):
        from bot import Bank
        with self.assertRaises(ValueError):
            Bank.load(self.path, strict=True, root=ROOT)


if __name__ == "__main__":
    unittest.main()
