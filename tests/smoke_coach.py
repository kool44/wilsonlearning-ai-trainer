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
    print("COACH SMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
