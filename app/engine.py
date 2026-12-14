"""Session engine: owns the step sequence. The LLM only fills in open answers, Q&A and the role-play.

Each step = a short authored script (instant, no LLM call) + one activity drawn at random from the step's pool:
  choice  multiple choice, graded locally and instantly
  order   put items in sequence, graded locally and instantly
  open    free answer, graded by the LLM against a rubric
Role-play steps pick one of several customer personas at random.
"""
from __future__ import annotations

import random
import re
import uuid

from . import knowledge, content, db
from .llm import get_provider

STATE_VERSION = 3
LETTERS = "ABCDEFGH"
REHEARSAL_TURNS = 8
_provider = None


def provider():
    global _provider
    if _provider is None:
        _provider = get_provider()
    return _provider


def _new_state(module_id: str, learner_name: str | None) -> dict:
    return {
        "v": STATE_VERSION,
        "module_id": module_id,
        "learner_name": learner_name,
        "step_idx": 0,
        "phase": "asked",          # asked | roleplay | done
        "act": None,               # the activity drawn for the current step
        "persona": None,           # the persona drawn for a role-play step
        "attempt": 0,
        "transcript": [],
        "scores": {},              # step_id -> {score, max_score, passed}
        "streak": 0,
        "history": [],
        "mode": "lesson",          # lesson | coach | rehearsal
        "lesson_started": False,
        "coach": {"turns": [], "plan": None, "rehearsal": None},
    }


def _load(session_id: str) -> dict | None:
    state = db.load(session_id)
    if not state or state.get("v") != STATE_VERSION:
        return None
    return state


def _step(module: dict, state: dict) -> dict | None:
    idx = state["step_idx"]
    return module["steps"][idx] if idx < len(module["steps"]) else None


def _progress(module: dict, state: dict) -> dict:
    step = _step(module, state)
    act = state.get("act") or {}
    mode = state.get("mode", "lesson")
    reh = state["coach"].get("rehearsal") if mode == "rehearsal" else None
    if mode != "lesson":
        transcript, persona, phase = (reh["transcript"], reh["persona"], "rehearsal") if reh else ([], None, "coach")
    else:
        transcript, persona, phase = state["transcript"], (state.get("persona") if state["phase"] == "roleplay" else None), state["phase"]
    return {
        "mode": mode,
        "lesson_phase": state["phase"],
        "lesson_started": state.get("lesson_started", False),
        "coach_turns": sum(1 for t in state["coach"]["turns"] if t["role"] == "user"),
        "has_plan": bool(state["coach"].get("plan")),
        "module_id": state["module_id"],
        "step_index": state["step_idx"],
        "step_total": len(module["steps"]),
        "step_id": step["id"] if step else None,
        "step_title": step["title"] if step else "Complete",
        "step_type": step["type"] if step else None,
        "phase": phase,
        "activity_type": act.get("type") if mode == "lesson" else None,
        "attempt": state["attempt"],
        "scores": state["scores"],
        "streak": state.get("streak", 0),
        "persona": persona,
        "turns_used": sum(1 for t in transcript if t["role"] == "salesperson"),
        "max_turns": REHEARSAL_TURNS if reh else (step.get("max_turns") if step else None),
        "steps": [{"id": s["id"], "title": s["title"], "type": s["type"]} for s in module["steps"]],
    }


def _bot(state: dict, text: str, kind: str, step: dict | None, extra: dict | None = None) -> dict:
    msg = {"role": "bot", "kind": kind, "text": text, "step_id": step["id"] if step else None}
    if extra:
        msg.update(extra)
    state["history"].append(msg)
    return msg


def _clean_name(raw: str | None) -> str | None:
    """First name only: letters, spaces, hyphens and apostrophes, 24 chars, capitalised."""
    name = re.sub(r"[^\w '\-]", "", (raw or ""), flags=re.UNICODE).replace("_", "").strip()
    name = (name.split() or [""])[0][:24]
    return (name[0].upper() + name[1:]) if name else None


def _personal(text: str, name: str | None) -> str:
    if name:
        return text.replace("{name}", name)
    text = re.sub(r"\s\{name\},", ",", text)
    text = re.sub(r",\s*\{name\}", "", text)
    text = re.sub(r"\{name\},\s*", "", text)
    text = text.replace("{name}", "").replace("  ", " ")
    return text[:1].upper() + text[1:]


# ------------------------------------------------------------------ activities
def _draw_activity(step: dict) -> dict:
    act = dict(random.choice(step["activities"]))
    if act["type"] == "choice":
        opts = list(enumerate(act["options"]))
        random.shuffle(opts)
        act["shown"] = [{"key": LETTERS[i], "text": t} for i, (_, t) in enumerate(opts)]
        act["correct_key"] = LETTERS[[orig for orig, _ in opts].index(act.get("answer", 0))]
        act["max_score"] = 1
    elif act["type"] == "order":
        items = list(act["items"])
        shuffled = items[:]
        while len(items) > 1 and shuffled == items:
            random.shuffle(shuffled)
        act["shown"] = [{"key": LETTERS[i], "text": t} for i, t in enumerate(shuffled)]
        act["correct_order"] = [LETTERS[shuffled.index(t)] for t in items]
        act["max_score"] = len(items)
    else:
        act["max_score"] = len(act["rubric"])
    return act


def _activity_msg(state: dict, step: dict) -> dict:
    act = state["act"]
    public = {"type": act["type"], "prompt": act["prompt"]}
    if act["type"] in ("choice", "order"):
        public["options"] = act["shown"]
    label = {"choice": "Quick check", "order": "Put it in order", "open": "Your turn"}[act["type"]]
    return _bot(state, act["prompt"], "activity", step, {"activity": public, "label": label})


def _graded_step(step: dict, act: dict) -> dict:
    """The step as the LLM grader sees it: question/rubric/model answer come from the drawn activity."""
    return {**step, "question": act["prompt"], "rubric": act["rubric"], "model_answer": act.get("model_answer")}


_SPOKEN = {"a": "A", "ay": "A", "eh": "A", "one": "A", "first": "A", "1": "A",
           "b": "B", "be": "B", "bee": "B", "two": "B", "second": "B", "2": "B",
           "c": "C", "see": "C", "sea": "C", "three": "C", "third": "C", "3": "C",
           "d": "D", "dee": "D", "four": "D", "fourth": "D", "4": "D",
           "e": "E", "five": "E", "fifth": "E", "5": "E"}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def _parse_choice(text: str, shown: list[dict]) -> str | None:
    keys = {o["key"] for o in shown}
    w = _words(text)
    for skip in ("option", "answer", "letter", "is", "its", "it's", "the", "i", "think", "say", "pick", "choose", "go", "with"):
        while w and w[0] == skip:
            w = w[1:]
    if w and _SPOKEN.get(w[0]) in keys and (len(w) <= 3 or w[0] in ("a", "b", "c", "d")):
        if not (w[0] == "a" and len(w) > 3):     # "a rep who..." is prose, not option A
            return _SPOKEN[w[0]]
    m = re.search(r"\b(?:option|answer|letter|it's|its|is|pick|choose|chose|with|say|go for)\s+([a-e])\b", text.lower())
    if m and m.group(1).upper() in keys:
        return m.group(1).upper()
    # Fuzzy match against option text (voice answers often paraphrase the option).
    said = set(_words(text))
    best, best_score = None, 0.0
    for o in shown:
        ow = set(_words(o["text"])) - {"the", "a", "and", "to", "of", "you", "is", "it", "so"}
        if not ow:
            continue
        s = len(ow & said) / len(ow)
        if s > best_score:
            best, best_score = o["key"], s
    return best if best_score >= 0.5 else None


def _parse_order(text: str, n: int) -> list[str] | None:
    keys = [_SPOKEN.get(w) for w in _words(text.replace("order:", " "))]
    keys = [k for k in keys if k and k in LETTERS[:n]]
    return keys if len(keys) == n and len(set(keys)) == n else None


PRAISE = ["Spot on!", "Nailed it.", "Exactly right.", "Yes, that's it.", "Perfect."]
NUDGE = ["Not quite.", "Close, but no.", "Good try, but not this time."]


def _praise(state: dict) -> str:
    s = state["streak"]
    base = random.choice(PRAISE)
    if s >= 3:
        return f"{base} That's {s} in a row!"
    return base


def _record(state: dict, step: dict, score: int, max_score: int, passed: bool) -> None:
    prev = state["scores"].get(step["id"])
    if prev and prev["score"] > score:
        return
    state["scores"][step["id"]] = {"score": score, "max_score": max_score, "passed": passed}


# ------------------------------------------------------------------ steps
def _enter_step(module: dict, state: dict) -> list[dict]:
    step = _step(module, state)
    state["attempt"] = 0
    state["transcript"] = []
    state["act"] = None
    state["persona"] = None
    name = state.get("learner_name")
    if step is None:
        state["phase"] = "done"
        total = sum(v["score"] for v in state["scores"].values())
        mx = sum(v["max_score"] for v in state["scores"].values())
        who = f"Great work, {name}." if name else "Great work."
        return [_bot(state, f"{who} That's the Relating module done. You scored {total} out of {mx}. "
                            "Remember: Credibility plus Empathy equals Trust. Open with a PPP and share your Ben Duffy on every call.",
                     "complete", None)]
    out = [_bot(state, _personal(b, name), "teach", step, {"beat": i + 1, "beats": len(step["script"])})
           for i, b in enumerate(step.get("script", []))]
    if step["type"] == "roleplay":
        state["phase"] = "roleplay"
        p = random.choice(step.get("personas") or [step["persona"]])
        state["persona"] = p
        first = p["situation"].split(". ")[0].rstrip(".")
        out.append(_bot(state, f"You're meeting {p['name']}, {p['role']}. {first}. Go ahead and open the meeting.",
                        "teach", step, {"persona_intro": True}))
        return out
    state["phase"] = "asked"
    state["act"] = _draw_activity(step)
    out.append(_activity_msg(state, step))
    return out


def _advance(module: dict, state: dict) -> list[dict]:
    state["step_idx"] += 1
    return _enter_step(module, state)


def start(module_id: str, learner_name: str | None = None, mode: str = "lesson") -> dict:
    module = content.get(module_id)
    session_id = uuid.uuid4().hex[:12]
    name = _clean_name(learner_name)
    state = _new_state(module_id, name)
    if mode == "coach":
        msgs = _coach_start(module, state)
    else:
        state["lesson_started"] = True
        msgs = _enter_step(module, state)
    db.save(session_id, module_id, state)
    return {"session_id": session_id, "messages": msgs, "progress": _progress(module, state)}


def get(session_id: str) -> dict | None:
    state = _load(session_id)
    if not state:
        return None
    module = content.get(state["module_id"])
    return {"session_id": session_id, "messages": state["history"], "progress": _progress(module, state)}


def _looks_like_question(text: str) -> bool:
    t = text.lower().strip()
    if not t:
        return False
    return t.endswith("?") or (len(t.split()) <= 25 and t.split()[0] in
                               ("what", "why", "how", "can", "could", "is", "does", "do", "when", "who", "which", "explain"))


# Things people say instead of answering. Matched only on short, whole utterances so real answers are never hijacked.
_INTENTS = {
    "repeat": ("repeat", "repeat that", "repeat please", "say that again", "say it again", "again", "come again", "pardon",
               "sorry", "what", "repeat the question", "what was the question", "can you repeat", "can you repeat that",
               "one more time", "once more", "replay"),
    "skip": ("skip", "skip this", "skip it", "skip this one", "next", "next one", "next question", "move on", "pass"),
    "dontknow": ("i don't know", "i dont know", "don't know", "dont know", "no idea", "not sure", "i'm not sure",
                 "im not sure", "idk", "no clue", "help", "help me", "hint", "a hint", "give me a hint", "i need a hint",
                 "i need help", "teach me", "i'm stuck", "im stuck", "stuck", "tell me", "tell me the answer",
                 "what's the answer", "whats the answer", "show me the answer", "i give up"),
    "restart": ("restart", "start over", "start again", "restart the module"),
}


def _intent(text: str) -> str | None:
    t = re.sub(r"[^a-z' ]", "", text.lower()).strip()
    t = re.sub(r"^(please|um|uh|sorry|hey|ok|okay)\s+|\s+(please|thanks)$", "", t).strip() or t
    for name, phrases in _INTENTS.items():
        if t in phrases:
            return name
    return None


def message(session_id: str, text: str) -> dict | None:
    state = _load(session_id)
    if not state:
        return None
    module = content.get(state["module_id"])
    step = _step(module, state)
    text = (text or "").strip()
    if state.get("mode", "lesson") == "lesson":
        text = text[:4000]        # lesson answers are short; the coach takes long pasted text and has its own limit
    out: list[dict] = []
    if not text:
        out.append(_bot(state, "I didn't catch anything there. Try again.", "info",
                        step if state.get("mode", "lesson") == "lesson" else None))
        db.save(session_id, state["module_id"], state)
        return {"session_id": session_id, "messages": out, "progress": _progress(module, state)}
    if state.get("mode", "lesson") != "lesson":
        state["history"].append({"role": "user", "text": text, "step_id": None, "coach": True})
        out += _coach_message(module, state, text)
        db.save(session_id, state["module_id"], state)
        return {"session_id": session_id, "messages": out, "progress": _progress(module, state)}
    state["history"].append({"role": "user", "text": text, "step_id": step["id"] if step else None})
    intent = _intent(text)

    if state["phase"] == "done" or step is None:
        if intent == "restart":
            out += _do_command(module, state, step, "restart")
        else:
            out.append(_bot(state, "The module is complete. Tap Restart to run it again, with fresh questions.", "info", None))
    elif intent == "restart":
        out.append(_bot(state, "To start over, tap Restart at the top. Your progress will be cleared.", "info", step))
    elif state["phase"] == "roleplay":
        if intent == "dontknow":
            out += _do_command(module, state, step, "hint")
        elif intent == "repeat":
            out += _do_command(module, state, step, "repeat_question")
        elif intent == "skip":
            out += _do_command(module, state, step, "skip")
        else:
            out += _roleplay_turn(module, state, step, text)
    elif intent in ("repeat", "skip"):
        out += _do_command(module, state, step, "repeat_question" if intent == "repeat" else "skip")
    else:
        act = state["act"]
        if intent == "dontknow":
            out += _dont_know(module, state, step, act)
        elif act["type"] == "choice":
            out += _choice_turn(module, state, step, act, text)
        elif act["type"] == "order":
            out += _order_turn(module, state, step, act, text)
        elif _looks_like_question(text) and len(text.split()) <= 25:
            out.append(_bot(state, provider().answer_question(module, step, text, step.get("script", [])), "answer", step))
            out.append(_activity_msg(state, step))
        elif len(_words(text)) < 4:
            out.append(_bot(state, "I need a bit more than that to give you useful feedback. A sentence or two is plenty. "
                                   "Or say 'hint' if you're stuck.", "info", step))
        else:
            out += _open_turn(module, state, step, act, text)

    db.save(session_id, state["module_id"], state)
    return {"session_id": session_id, "messages": out, "progress": _progress(module, state)}


def _dont_know(module, state, step, act) -> list[dict]:
    """'I don't know' / 'hint'. Quick checks reveal the answer and move on; open questions get a nudge, no penalty."""
    state["streak"] = 0
    if act["type"] == "choice":
        right = next(o for o in act["shown"] if o["key"] == act["correct_key"])
        _record(state, step, 0, 1, False)
        out = [_bot(state, f"No problem. It's {right['key']}: {right['text']}. {act['why']}", "feedback", step,
                    {"score": 0, "max_score": 1, "passed": False, "chosen": None, "correct": act["correct_key"], "quick": True})]
        return out + _advance(module, state)
    if act["type"] == "order":
        n = len(act["items"])
        _record(state, step, 0, n, False)
        out = [_bot(state, f"No problem. The order is: {', '.join(act['items'])}. {act['why']}", "feedback", step,
                    {"score": 0, "max_score": n, "passed": False, "chosen_order": [], "correct_order": act["correct_order"], "quick": True})]
        return out + _advance(module, state)
    tips = act["rubric"]
    tip = tips[min(state["attempt"], len(tips) - 1)].rstrip(".")
    return [_bot(state, f"No problem, here's a nudge. A strong answer does this: {tip[0].lower() + tip[1:]}. "
                        "Give it a go in your own words, or say 'skip' to move on.", "hint", step)]


def _not_understood(module, state, step, act, text, how: str) -> list[dict]:
    if _looks_like_question(text):
        return [_bot(state, provider().answer_question(module, step, text, step.get("script", [])), "answer", step),
                _activity_msg(state, step)]
    return [_bot(state, how, "info", step)]


def _choice_turn(module, state, step, act, text) -> list[dict]:
    key = None if (text.endswith("?") and len(_words(text)) > 2) else _parse_choice(text, act["shown"])
    if key is None:
        return _not_understood(module, state, step, act, text, "I couldn't match that to an option. Tap one, or say its letter. You can also say 'hint' or 'skip'.")
    correct = key == act["correct_key"]
    right = next(o for o in act["shown"] if o["key"] == act["correct_key"])
    if correct:
        state["streak"] += 1
        fb = f"{_praise(state)} {act['why']}"
    else:
        state["streak"] = 0
        fb = f"{random.choice(NUDGE)} It's {right['key']}: {right['text']}. {act['why']}"
    _record(state, step, int(correct), 1, correct)
    out = [_bot(state, fb, "feedback", step, {"score": int(correct), "max_score": 1, "passed": correct,
                                               "chosen": key, "correct": act["correct_key"], "quick": True})]
    return out + _advance(module, state)


def _order_turn(module, state, step, act, text) -> list[dict]:
    n = len(act["correct_order"])
    got = _parse_order(text, n)
    if got is None:
        return _not_understood(module, state, step, act, text,
                               f"I need all {n} items. Tap them in order, or say the {n} letters in order. You can also say 'hint' or 'skip'.")
    right = sum(1 for a, b in zip(got, act["correct_order"]) if a == b)
    perfect = right == n
    if perfect:
        state["streak"] += 1
        fb = f"{_praise(state)} {act['why']}"
    else:
        state["streak"] = 0
        fb = f"{right} of {n} in the right spot. The order is: {', '.join(act['items'])}. {act['why']}"
    _record(state, step, right, n, perfect)
    out = [_bot(state, fb, "feedback", step, {"score": right, "max_score": n, "passed": perfect,
                                               "chosen_order": got, "correct_order": act["correct_order"], "quick": True})]
    return out + _advance(module, state)


def _open_turn(module, state, step, act, text) -> list[dict]:
    state["attempt"] += 1
    last = state["attempt"] >= act.get("max_attempts", 2)
    g = provider().grade(module, _graded_step(step, act), text, state["attempt"], last)
    passed = g["score"] >= act.get("pass_score", 1)
    state["streak"] = state["streak"] + 1 if passed else 0
    _record(state, step, g["score"], g["max_score"], passed)
    out = [_bot(state, g["feedback"], "feedback", step,
                {"score": g["score"], "max_score": g["max_score"], "met": g["met"], "missed": g["missed"], "passed": passed})]
    if passed or last:
        return out + _advance(module, state)
    out.append(_bot(state, "Have another go. Just add what's missing.", "retry", step))
    return out


def _roleplay_turn(module: dict, state: dict, step: dict, text: str) -> list[dict]:
    rp_step = {**step, "persona": state["persona"]}
    end_words = ("end call", "end the call", "stop the call", "finish call")
    wants_end = any(w in text.lower() for w in end_words)
    if not wants_end:
        state["transcript"].append({"role": "salesperson", "text": text})
    sales_turns = sum(1 for t in state["transcript"] if t["role"] == "salesperson")
    if wants_end or sales_turns >= step.get("max_turns", 6):
        if not sales_turns:
            g = {"score": 0, "max_score": len(step["rubric"]), "met": [], "missed": step["rubric"],
                 "feedback": "You ended the call before saying anything, so there's nothing to score yet. Let's move on."}
        else:
            g = provider().grade_roleplay(module, rp_step, state["transcript"])
        passed = g["score"] >= step.get("pass_score", 1)
        _record(state, step, g["score"], g["max_score"], passed)
        out = [_bot(state, g["feedback"], "feedback", step,
                    {"score": g["score"], "max_score": g["max_score"], "met": g["met"], "missed": g["missed"],
                     "passed": passed})]
        return out + _advance(module, state)
    reply = provider().roleplay_reply(module, rp_step, state["transcript"])
    state["transcript"].append({"role": "customer", "text": reply})
    return [_bot(state, reply, "customer", step, {"speaker": state["persona"]["name"]})]


def _do_command(module: dict, state: dict, step: dict | None, cmd: str) -> list[dict]:
    out: list[dict] = []
    if cmd == "skip" and step is not None:
        mx = (state.get("act") or {}).get("max_score") or len(step.get("rubric", [])) or 1
        state["scores"].setdefault(step["id"], {"score": 0, "max_score": mx, "passed": False})
        state["streak"] = 0
        out += _advance(module, state)
    elif cmd in ("repeat", "repeat_question") and step is not None:
        # repeat = replay the lesson then the question; repeat_question = just the question (or the customer's last line)
        name = state.get("learner_name")
        if cmd == "repeat" and state["phase"] != "roleplay":
            out += [_bot(state, _personal(b, name), "teach", step, {"beat": i + 1, "beats": len(step["script"])})
                    for i, b in enumerate(step.get("script", []))]
        if state["phase"] == "asked" and state.get("act"):
            out.append(_activity_msg(state, step))
        elif state["phase"] == "roleplay":
            last = next((t["text"] for t in reversed(state["transcript"]) if t["role"] == "customer"), None)
            p = state["persona"]
            if last:
                out.append(_bot(state, last, "customer", step, {"speaker": p["name"]}))
            else:
                out.append(_bot(state, f"You're the salesperson meeting {p['name']}, {p['role']}. Open the meeting with your "
                                       "Purpose, Process and Payoff. Say 'end call' when you're done.", "teach", step))
    elif cmd == "hint" and step is not None and state["phase"] == "roleplay":
        out.append(_bot(state, provider().hint(module, {**step, "persona": state["persona"]}, state["transcript"]), "hint", step))
    elif cmd == "hint" and step is not None and state["phase"] == "asked":
        out += _dont_know(module, state, step, state["act"])
    elif cmd == "end_call" and step is not None and state["phase"] == "roleplay":
        out += _roleplay_turn(module, state, step, "end call")
    elif cmd == "restart":
        state.update(_new_state(state["module_id"], state.get("learner_name")))
        state["lesson_started"] = True
        out += _enter_step(module, state)
    elif step is None:
        out.append(_bot(state, "The module is complete. Tap Restart to run it again.", "info", None))
    else:
        out.append(_bot(state, "That isn't available at this point.", "info", step))
    return out


def command(session_id: str, cmd: str) -> dict | None:
    state = _load(session_id)
    if not state:
        return None
    module = content.get(state["module_id"])
    if cmd in COACH_COMMANDS:
        out = _coach_command(module, state, cmd)
    elif state.get("mode", "lesson") != "lesson" and cmd != "restart":
        out = [_bot(state, "That belongs to the lesson. Tap Back to lesson first.", "info", None)]
    else:
        out = _do_command(module, state, _step(module, state), cmd)
    db.save(session_id, state["module_id"], state)
    return {"session_id": session_id, "messages": out, "progress": _progress(module, state)}


# ------------------------------------------------------------------ meeting-prep coach
# A learner brings a real upcoming meeting. The coach applies the module to it, can put the result on one page
# (the Relating Planner), and can play that customer so the learner rehearses. It sits beside the lesson: entering
# and leaving it never changes lesson progress.
COACH_COMMANDS = ("coach_start", "coach_end", "coach_plan", "coach_rehearse", "coach_end_call", "coach_hint", "coach_new")


def _coach_context(module: dict, state: dict) -> dict:
    """What the coach knows about this learner: lesson results and their own longer answers."""
    titles = {s["id"]: s["title"] for s in module["steps"]}
    results = [f"{titles[sid]}: {v['score']} of {v['max_score']}" for sid, v in state["scores"].items() if sid in titles]
    answers = [{"step": titles[m["step_id"]], "text": m["text"][:600]}
               for m in state["history"]
               if m.get("role") == "user" and m.get("step_id") in titles and len(m["text"].split()) >= 12]
    return {"name": state.get("learner_name"), "results": results, "answers": answers[-6:]}


def _coach_say(state: dict, text: str, kind: str = "coach", extra: dict | None = None) -> dict:
    if kind == "coach":
        turn = {"role": "coach", "text": text}
        if extra and extra.get("draft"):
            turn["draft"] = extra["draft"]          # kept so "shorter" / "more subtle" can revise it next turn
        state["coach"]["turns"].append(turn)
    return _bot(state, text, kind, None, extra)


MAX_COACH_INPUT = 20000      # characters; room for a pasted proposal or call notes


def _pick_cards(state: dict, text: str) -> list[str]:
    """Course cards to load for this request. Each card enters a conversation once and then stays in it."""
    turns = state["coach"]["turns"]
    loaded = {c for t in turns for c in (t.get("cards") or [])}
    ids = knowledge.search(text, exclude=loaded)
    non_latin = knowledge.mostly_non_latin(text)
    # Short follow-ups ("shorter", "more formal") are edits of the last draft, not new topics: no lookup for those.
    long_enough = len(text.strip()) >= ((30 if loaded else 6) if non_latin else 20)
    if not ids and long_enough and (non_latin or not loaded or len(text.split()) >= 5):
        # keyword search is English-centred; let the model place requests it cannot (other languages, odd phrasing)
        ids = [i for i in provider().coach_route(text) if i not in loaded]
    return ids


def _coach_start(module: dict, state: dict) -> list[dict]:
    state["mode"] = "coach"
    name = state.get("learner_name")
    if state["coach"]["turns"]:
        return [_coach_say(state, "Welcome back. Let's pick up your meeting prep where we left it. What would you like to work on?")]
    hi = f"Let's get you ready for a real meeting, {name}." if name else "Let's get you ready for a real meeting."
    return [_coach_say(state, f"{hi} Tell me who you're meeting and what it's for, or just ask for what you need: "
                              "discovery questions, a Discovery Agreement, an answer to a price objection, "
                              "a negotiation plan. You can paste a draft and I'll improve it. Any language works.")]


def _coach_message(module: dict, state: dict, text: str) -> list[dict]:
    if state["mode"] == "rehearsal":
        return _rehearsal_turn(module, state, text)
    intent = _intent(text)
    if intent == "restart":
        return [_bot(state, "To start the lesson over, tap Restart at the top. To prepare a different meeting, tap New meeting.", "info", None)]
    if len(text) > MAX_COACH_INPUT:
        return [_bot(state, f"That is longer than I can take in one go ({len(text):,} characters; the limit is "
                            f"{MAX_COACH_INPUT:,}). Paste the part you most want help with.", "info", None)]
    cards = _pick_cards(state, text)
    state["coach"]["turns"].append({"role": "user", "text": text, "cards": cards})
    r = provider().coach_reply(module, _coach_context(module, state), state["coach"]["turns"])
    extra = {"lang": r["lang"]}
    if r["draft"]:
        extra["draft"] = {"title": r["draft_title"] or "Draft", "text": r["draft"]}
    if cards:
        extra["sources"] = knowledge.sources(cards)
    return [_coach_say(state, r["say"], "coach", extra)]


def _coach_command(module: dict, state: dict, cmd: str) -> list[dict]:
    coach = state["coach"]
    said = sum(1 for t in coach["turns"] if t["role"] == "user")
    if cmd == "coach_start":
        if state["mode"] != "lesson":
            return [_bot(state, "You're already in meeting prep.", "info", None)]
        return _coach_start(module, state)
    if state["mode"] == "lesson":
        return [_bot(state, "Open Meeting prep first.", "info", _step(module, state))]
    if cmd == "coach_end":
        coach["rehearsal"] = None
        state["mode"] = "lesson"
        if not state.get("lesson_started"):
            state["lesson_started"] = True
            return _enter_step(module, state)
        step = _step(module, state)
        if step is None:
            return [_bot(state, "Back to your results. Your meeting prep is saved; open Meeting prep to continue it.", "info", None)]
        return [_bot(state, "Back to the lesson. Here's where you were.", "info", step)] + _do_command(module, state, step, "repeat_question")
    if cmd == "coach_new":
        state["coach"] = {"turns": [], "plan": None, "rehearsal": None}
        state["mode"] = "lesson"
        return _coach_start(module, state)
    if cmd == "coach_end_call":
        if state["mode"] != "rehearsal":
            return [_bot(state, "There's no rehearsal running.", "info", None)]
        return _rehearsal_turn(module, state, "end call")
    if cmd == "coach_hint":
        if state["mode"] != "rehearsal":
            return [_bot(state, "Just ask me. That's what I'm here for.", "info", None)]
        rp = {**_roleplay_step(module), "persona": coach["rehearsal"]["persona"]}
        return [_bot(state, provider().hint(module, rp, coach["rehearsal"]["transcript"]), "hint", None)]
    if state["mode"] == "rehearsal":
        return [_bot(state, "Finish the rehearsal first: tap End call.", "info", None)]
    if said == 0:
        return [_bot(state, "Tell me about the meeting first: who you're meeting and what it's for. Then I can do that.", "info", None)]
    if cmd == "coach_plan":
        plan = provider().coach_plan(module, _coach_context(module, state), coach["turns"])
        if not plan:
            return [_bot(state, "I couldn't put the planner together just then. Try again.", "info", None)]
        coach["plan"] = plan
        gaps = [g for g in plan.get("gaps", []) if g]
        tail = (" I had to guess in a few places. Tell me about " + ", ".join(gaps[:3]) + " and I'll tighten it."
                if gaps else " Read it through, and tell me what you'd change.")
        coach["turns"].append({"role": "coach", "text": "I wrote up the Relating Planner for this meeting: " + _plan_text(plan)})
        return [_bot(state, "Here's your Relating Planner for this meeting." + tail, "plan", None, {"plan": plan})]
    if cmd == "coach_rehearse":
        persona = provider().coach_persona(module, coach["turns"])
        if not persona.get("name"):
            return [_bot(state, "I couldn't set up the rehearsal just then. Try again.", "info", None)]
        coach["rehearsal"] = {"persona": persona, "transcript": []}
        state["mode"] = "rehearsal"
        return [_bot(state, f"Let's rehearse it. I'll play {persona['name']}, {persona['role']}. Open the meeting exactly as "
                            "you plan to. Say 'end call' when you're done, and I'll tell you how it went.", "teach", None,
                     {"persona_intro": True})]
    return [_bot(state, "That isn't available at this point.", "info", None)]


def _plan_text(plan: dict) -> str:
    bd = " ".join(f"Q: {b['question']} A: {b['answer']}" for b in plan.get("ben_duffy", []))
    return (f"Objective: {plan.get('objective')} Purpose: {plan.get('purpose')} Process: {plan.get('process')} "
            f"Payoff: {plan.get('payoff')} Check: {plan.get('check')} Ben Duffy: {bd}")


def _roleplay_step(module: dict) -> dict:
    return next(s for s in module["steps"] if s["type"] == "roleplay")


def _rehearsal_turn(module: dict, state: dict, text: str) -> list[dict]:
    coach = state["coach"]
    reh = coach["rehearsal"]
    rp = {**_roleplay_step(module), "persona": reh["persona"]}
    intent = _intent(text)
    if intent == "dontknow":
        return [_bot(state, provider().hint(module, rp, reh["transcript"]), "hint", None)]
    wants_end = any(w in text.lower() for w in ("end call", "end the call", "stop the call", "finish call"))
    if not wants_end:
        reh["transcript"].append({"role": "salesperson", "text": text})
    turns = sum(1 for t in reh["transcript"] if t["role"] == "salesperson")
    if wants_end or turns >= REHEARSAL_TURNS:
        coach["rehearsal"] = None
        state["mode"] = "coach"
        if not turns:
            return [_coach_say(state, "No problem, we'll skip the rehearsal. What would you like to work on?")]
        g = provider().grade_roleplay(module, rp, reh["transcript"])
        passed = g["score"] >= rp.get("pass_score", 1)
        coach["turns"].append({"role": "coach", "text": f"Rehearsal feedback I gave ({g['score']} of {g['max_score']}): {g['feedback']}"})
        return [_bot(state, g["feedback"], "feedback", None,
                     {"score": g["score"], "max_score": g["max_score"], "met": g["met"], "missed": g["missed"], "passed": passed}),
                _coach_say(state, "Want to fix one of those and run it again, or adjust your plan first?")]
    reply = provider().roleplay_reply(module, rp, reh["transcript"])
    reh["transcript"].append({"role": "customer", "text": reply})
    return [_bot(state, reply, "customer", None, {"speaker": reh["persona"]["name"]})]
