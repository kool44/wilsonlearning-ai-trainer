"""Smoke test of the meeting-prep coach with the mock provider.

Run:  LLM_PROVIDER=mock python -m tests.smoke_coach
"""
import os
import sys
import tempfile

os.environ.setdefault("LLM_PROVIDER", "mock")
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

M = "csp-m2-relating"


def main() -> int:
    with TestClient(app) as c:
        def cmd(sid, name):
            return c.post(f"/api/session/{sid}/command", json={"cmd": name}).json()

        def say(sid, text):
            return c.post(f"/api/session/{sid}/message", json={"text": text}).json()

        def kinds(r):
            return [m["kind"] for m in r["messages"]]

        # 1. start straight in meeting prep, no lesson yet
        r = c.post("/api/session", json={"module_id": M, "learner_name": "sam", "mode": "coach"}).json()
        sid = r["session_id"]
        assert r["progress"]["phase"] == "coach" and kinds(r) == ["coach"] and "Sam" in r["messages"][0]["text"], r
        assert not r["progress"]["lesson_started"]

        # planner and rehearsal need at least one thing said
        assert kinds(cmd(sid, "coach_plan")) == ["info"]
        assert kinds(cmd(sid, "coach_rehearse")) == ["info"]
        # lesson commands are refused, not applied
        r = cmd(sid, "skip")
        assert kinds(r) == ["info"] and r["progress"]["step_index"] == 0 and r["progress"]["scores"] == {}

        r = say(sid, "I'm meeting Raj, ops head at a logistics firm, first meeting, he agreed reluctantly.")
        assert kinds(r) == ["coach"] and r["progress"]["coach_turns"] == 1
        r = say(sid, "skip")                       # lesson words are just conversation here
        assert kinds(r) == ["coach"] and r["progress"]["phase"] == "coach"
        assert kinds(say(sid, "")) == ["info"]

        r = cmd(sid, "coach_plan")
        assert kinds(r) == ["plan"] and r["messages"][0]["plan"]["purpose"] and r["progress"]["has_plan"], r
        print("coach chat + planner ok")

        # 2. rehearse against the described customer
        r = cmd(sid, "coach_rehearse")
        assert r["progress"]["phase"] == "rehearsal" and r["progress"]["persona"]["name"] == "Alex Rivera", r["progress"]
        assert kinds(cmd(sid, "coach_plan")) == ["info"]          # not mid-call
        r = say(sid, "Thanks for the time. The purpose today is to understand your situation. Does that work?")
        assert kinds(r) == ["customer"] and r["progress"]["turns_used"] == 1
        assert kinds(say(sid, "help")) == ["hint"]
        assert kinds(cmd(sid, "coach_hint")) == ["hint"]
        r = cmd(sid, "coach_end_call")
        assert kinds(r) == ["feedback", "coach"] and r["progress"]["phase"] == "coach", r
        assert r["progress"]["scores"] == {}, "rehearsal must not touch the lesson score"
        print("rehearsal ok:", r["messages"][0]["score"], "/", r["messages"][0]["max_score"])

        # ending a rehearsal with nothing said is harmless
        cmd(sid, "coach_rehearse")
        r = cmd(sid, "coach_end_call")
        assert kinds(r) == ["coach"] and r["progress"]["phase"] == "coach"

        # 3. leaving prep starts the lesson the first time
        r = cmd(sid, "coach_end")
        assert r["progress"]["phase"] == "asked" and r["progress"]["lesson_started"] and kinds(r)[-1] == "activity", r
        assert kinds(cmd(sid, "coach_plan")) == ["info"]          # not in prep
        step_before = r["progress"]["step_index"]

        # 4. dip into prep mid-lesson and come back to the same question
        r = cmd(sid, "coach_start")
        assert r["progress"]["phase"] == "coach" and "Welcome back" in r["messages"][0]["text"]
        r = cmd(sid, "coach_end")
        assert r["progress"]["phase"] == "asked" and r["progress"]["step_index"] == step_before and kinds(r) == ["info", "activity"], kinds(r)

        # 5. new meeting clears the old prep; resume keeps mode
        cmd(sid, "coach_start")
        r = cmd(sid, "coach_new")
        assert r["progress"]["coach_turns"] == 0 and not r["progress"]["has_plan"] and r["progress"]["phase"] == "coach"
        g = c.get(f"/api/session/{sid}").json()
        assert g["progress"]["phase"] == "coach"
        r = cmd(sid, "restart")
        assert r["progress"]["phase"] == "asked" and r["progress"]["step_index"] == 0 and r["progress"]["mode"] == "lesson"
        print("enter/leave/new/restart ok")

        # 6. a lesson-first session carries lesson answers into the coach context
        from app import engine
        r = c.post("/api/session", json={"module_id": M, "learner_name": "Sam"}).json()
        sid2 = r["session_id"]
        st = engine.db.load(sid2)
        st["history"].append({"role": "user", "step_id": "ppp_write", "text": "The purpose of this call is to learn how your team handles fleet maintenance today and share how we work."})
        st["scores"]["ppp_write"] = {"score": 3, "max_score": 4, "passed": True}
        engine.db.save(sid2, M, st)
        ctx = engine._coach_context(engine.content.get(M), engine.db.load(sid2))
        assert ctx["results"] == ["Write your own PPP: 3 of 4"] and ctx["answers"][0]["step"] == "Write your own PPP", ctx
        print("lesson context ok")
        # ---------------------------------------------------------------- full-course coach
        from app import knowledge
        cards = knowledge.cards()
        courses = {c["course"] for c in cards.values()}
        assert {"The Counselor Salesperson", "Negotiating to Yes"} <= courses, courses
        mods = {c["module"] for c in cards.values()}
        for needed in ("Discovering", "Advocating", "Supporting"):
            assert any(needed in m for m in mods), f"no cards for {needed}"
        cmap = knowledge.course_map()
        assert all(c["id"] in cmap for c in cards.values())

        def new_coach():
            r = c.post("/api/session", json={"module_id": M, "learner_name": "Sam", "mode": "coach"}).json()
            return r["session_id"]

        def turns(sid):
            return engine.db.load(sid)["coach"]["turns"]

        # item 3: each real request loads cards from the right part of the right course, and gets a draft back
        requests = [
            ("discovery questions", "Give me discovery questions for a first meeting with a CFO at a mid-size bank.",
             "The Counselor Salesperson", "Discovering"),
            ("discovery agreement", "Write a Discovery Agreement summarising what I learned from the plant manager.",
             "The Counselor Salesperson", "Discovering"),
            ("SAB + motives", "Write SAB statements matched to her task motives and personal motives.",
             "The Counselor Salesperson", "Advocating"),
            ("price objection", "The customer says our price is too high and wants a discount because a competitor is cheaper.",
             "", ""),
            ("gone silent", "My client has gone silent since I sent the proposal two weeks ago. What do I do?",
             "The Counselor Salesperson", ""),
            ("positions vs interests", "Explain positions versus interests for my negotiation with this buyer.",
             "Negotiating to Yes", ""),
            ("procurement / hard bargainer", "I'm negotiating with procurement and their buyer is a hard bargainer.",
             "Negotiating to Yes", ""),
        ]
        for label, text, course, module in requests:
            sid3 = new_coach()
            r = say(sid3, text)
            m = r["messages"][0]
            used = [cards[i] for i in turns(sid3)[-2]["cards"]]
            assert used, f"{label}: no course cards loaded"
            assert len(used) <= knowledge.MAX_CARDS_PER_TURN
            if course:
                assert any(u["course"] == course for u in used), f"{label}: {[u['id'] for u in used]}"
            if module:
                assert any(module in u["module"] for u in used), f"{label}: {[u['module'] for u in used]}"
            assert m["kind"] == "coach" and m["draft"]["text"] and m["sources"], f"{label}: {m}"   # item 4: draft first
            assert len(m["text"].split()) <= 120, f"{label}: spoken part too long"
        print("item 3 ok: 7 real requests load the right course cards and return a draft")

        # only relevant parts are loaded, and a card enters a conversation once
        sid4 = new_coach()
        say(sid4, "Give me discovery questions for a CFO at a bank.")
        first = set(turns(sid4)[-2]["cards"])
        say(sid4, "More discovery questions please, for the head of IT.")
        assert not (first & set(turns(sid4)[-2]["cards"])), "cards were loaded twice"
        assert len(first) < len(cards) / 4

        # item 4: a direct request is answered with a draft straight away, with at most one question
        sid5 = new_coach()
        m = say(sid5, "Write me a PPP for a first meeting with a hospital procurement head.")["messages"][0]
        assert m["draft"]["text"] and m["text"].count("?") <= 1, m
        print("item 4 ok: direct request gets a draft first")

        # item 5: long pasted text is accepted whole and comes back as a full written version
        pasted = "Here are my rough notes for the Discovery Agreement. " + " ".join(f"point{i} about the client situation" for i in range(400))
        assert len(pasted.split()) > 2000
        m = say(sid5, pasted)["messages"][0]
        assert m["kind"] == "coach" and pasted in m["draft"]["text"], "pasted text was cut"
        assert len(m["text"].split()) <= 120, "spoken part must stay short"
        assert turns(sid5)[-2]["text"] == pasted
        r = say(sid5, "x" * 20001)
        assert kinds(r) == ["info"] and "longer than" in r["messages"][0]["text"], r
        assert turns(sid5)[-1]["role"] == "coach", "oversized input must not be stored as a turn"
        print("item 5 ok: long paste kept whole, full draft returned, spoken part short")

        # item 6: follow-up edits revise the last draft
        sid6 = new_coach()
        d1 = say(sid6, "Write me a PPP for a first meeting with a retail buyer.")["messages"][0]["draft"]
        assert "ChatBot Pro" in d1["text"]
        d2 = say(sid6, "remove product names")["messages"][0]["draft"]
        assert d2["title"] == d1["title"] and "ChatBot Pro" not in d2["text"] and "our solution" in d2["text"], d2
        d3 = say(sid6, "shorter")["messages"][0]["draft"]
        assert 0 < len(d3["text"]) < len(d2["text"]) and d3["text"].split()[:3] == d2["text"].split()[:3], d3
        d4 = say(sid6, "more subtle")["messages"][0]["draft"]
        assert d4["text"].startswith(d3["text"])
        stored = [t for t in turns(sid6) if t["role"] == "coach" and t.get("draft")]
        assert len(stored) == 4, "every draft must be kept in the conversation"
        from app import llm
        shown = llm._coach_messages(turns(sid6))
        assert "<draft" in shown[-1]["content"] and "<course_reference>" in shown[2]["content"] and shown[2]["role"] == "user"
        print("item 6 ok: shorter / more subtle / remove product names revise the last draft")

        # item 7: reply follows the user's language
        sid7 = new_coach()
        m = say(sid7, "銀行のCFOとの初回面談で使えるディスカバリーの質問を作ってください。")["messages"][0]
        assert m["lang"] == "ja" and m["draft"]["text"], m
        assert any("Discovering" in cards[i]["module"] for i in turns(sid7)[-2]["cards"]), turns(sid7)[-2]["cards"]
        m = say(sid7, "値引きを要求されました。どう対応すればいいですか。")["messages"][0]
        assert m["lang"] == "ja" and turns(sid7)[-2]["cards"], "Japanese price request found no course card"
        m = say(new_coach(), "Write me a PPP for a first meeting.")["messages"][0]
        assert m["lang"] == "en"
        print("item 7 ok: Japanese in, Japanese out, right cards loaded")

        # planner and rehearsal still work on a conversation that holds cards and drafts
        r = cmd(sid6, "coach_plan")
        assert kinds(r) == ["plan"]
        r = cmd(sid6, "coach_rehearse")
        assert r["progress"]["phase"] == "rehearsal"
        r = cmd(sid6, "coach_end_call")
        assert r["progress"]["phase"] == "coach"
        print("planner + rehearsal ok after drafts")
    print("COACH SMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
