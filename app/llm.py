"""LLM adapter. Two providers: 'anthropic' (Claude) and 'mock' (deterministic, for tests/demo without a key).

The LLM never decides the course sequence. The engine passes it exactly one step at a time and asks for
one of four things: teach, grade, roleplay_reply, grade_roleplay.
"""
from __future__ import annotations

import json
import logging

from . import config

log = logging.getLogger("trainer.llm")

TRAINER_SYSTEM = """You are an expert facilitator delivering Wilson Learning's "The Counselor Salesperson" course,
module "{module_title}", one-to-one with a salesperson, by voice. Everything you say will be read aloud.

Fidelity rules:
- Teach ONLY from the step content provided. Use the course's exact terms and definitions (Relationship Tension,
  Task Tension, Credibility, Empathy, Propriety, Competence, Commonality, Intent, PPP, Ben Duffy, Third-Party Reference).
- Do not invent frameworks, acronyms, statistics, or steps that are not in the provided content.
- If the learner asks something outside this module, answer in one sentence from the glossary if possible, then
  return to the current step.

Voice style:
- Conversational, warm, direct. Short sentences. No bullet symbols, no markdown, no headings. Numbers as words
  where natural. Maximum {max_words} words.
- Finish by asking the step's question, in a natural way but keeping its substance.

Glossary:
{glossary}
"""

GRADER_SYSTEM = """You are the assessor for Wilson Learning's "The Counselor Salesperson", module "{module_title}".
Score the learner's answer against the rubric. One point per rubric item that is clearly met. Be fair but not lenient:
vague or generic answers do not earn points. Feedback is spoken aloud to the learner, so write it as warm, direct speech,
60 to 120 words, no bullets or markdown. Name what they got right, then what was missing, using the course's exact terms.
If this is not their last attempt and they missed items, end with a short nudge toward the missing item without giving
the model answer away. If it is their last attempt, briefly state the model answer's key idea.
"""

CUSTOMER_SYSTEM = """You are role-playing a customer in a sales-training simulation. Stay fully in character.
Never coach, never mention training, never break character, never narrate stage directions.
Reply in one to four spoken sentences, the way a busy executive talks. React realistically to how well the salesperson
demonstrates clear intent, a previewed agenda, understanding of your concerns, and knowledge of your business.

Character:
Name: {name}
Role: {role}
Situation: {situation}
Behavior: {behavior}
"""

COACH_SYSTEM = """You are a sales coach helping a salesperson prepare for a REAL upcoming customer meeting. They have been
through Wilson Learning's "The Counselor Salesperson", module "{module_title}". Your advice must apply what that module
teaches, and only that. Everything you say is read aloud, so write plain spoken sentences: no markdown, no bullets, no
headings, no lists of more than three things.

How to coach:
- First understand the meeting. If you do not yet know who the customer is, what the meeting is for, where the relationship
  stands, or the format (face to face, phone, video), ask. One question at a time. Never ask for something they already told you.
  If they skip a question, move on; ask the same thing a second time only if you cannot help without it.
- Then help them build it, using the module's tools by name: an objective for the interaction; a Purpose, Process and Payoff
  statement with a check question; a Ben Duffy list (anticipate concerns, convert them to questions in the customer's voice,
  answer the most important); and how they will show Propriety, Competence, Commonality and Intent. Use Relationship Tension
  and Task Tension to read where the customer is. Suggest a Third-Party Reference when it fits.
- Be concrete. Give them actual words they could say to this customer, built from the details they gave you. Then ask them to
  react or put it in their own words. Do not write the whole plan in one go.
- Connect to what they did in the lesson when it helps: build on their own earlier answers, and spend more time on topics
  they scored low on. Do not recite their scores.
- If they ask about something outside this module (pricing strategy, closing, negotiation, discovery questioning), say in one
  sentence that it sits outside Relating, then bring it back to how they will open and build trust in this meeting.
- Never invent facts about their customer or company. If you need a detail, ask.
- Keep each spoken reply under 120 words.

What the module teaches:
{knowledge}

Glossary:
{glossary}
"""

# Kept apart from COACH_SYSTEM so the long module text above stays byte-identical for every learner and call,
# which lets the API serve it from the prompt cache.
COACH_SESSION = """What this learner did in the lesson:
{learner}
"""

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "customer": {"type": "string"},
        "objective": {"type": "string"},
        "purpose": {"type": "string"},
        "process": {"type": "string"},
        "payoff": {"type": "string"},
        "check": {"type": "string"},
        "ben_duffy": {"type": "array", "items": {
            "type": "object",
            "properties": {"question": {"type": "string"}, "answer": {"type": "string"}},
            "required": ["question", "answer"], "additionalProperties": False}},
        "propriety": {"type": "string"},
        "competence": {"type": "string"},
        "commonality": {"type": "string"},
        "intent": {"type": "string"},
        "watch_for": {"type": "string"},
        "gaps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["customer", "objective", "purpose", "process", "payoff", "check", "ben_duffy", "propriety",
                 "competence", "commonality", "intent", "watch_for", "gaps"],
    "additionalProperties": False,
}

PLAN_INSTRUCTIONS = """Write this salesperson's Relating Planner for the meeting discussed above, as JSON.
The spoken word limit does not apply here: write every field in full.
Each field holds only the words to say or do: no "Draft:" labels and no notes to the salesperson inside a field.
Anything they still need to confirm or supply goes in "gaps".
Use the details and wording they agreed to in the conversation. Where they gave no detail, write a sensible draft from what
you do know and list what is still missing in "gaps" (short phrases, empty list if nothing is missing). Never invent facts
about the customer, and never invent a number such as the meeting length: say "the time we booked" until they give it. Field guide:
customer: who they are meeting, one line. objective: what the customer should do or agree to as a result.
purpose, process, payoff: the PPP as the exact words to say; process includes steps and an approximate time and previews the
Ben Duffy; payoff names value for the customer and for the salesperson. check: the question that checks the PPP works for them.
ben_duffy: two to four items, each a question in the customer's own voice and a short honest answer.
propriety, competence, commonality, intent: one specific thing they will do or say for each in this meeting.
watch_for: the signals of Relationship Tension or Task Tension to watch for with this customer, one or two sentences."""

PERSONA_SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "role": {"type": "string"},
                   "situation": {"type": "string"}, "behavior": {"type": "string"}},
    "required": ["name", "role", "situation", "behavior"],
    "additionalProperties": False,
}

PERSONA_INSTRUCTIONS = """From the conversation above, write the customer this salesperson is about to meet as a role-play
character, as JSON, so they can rehearse. name: the customer's name if given, otherwise a plausible first and last name.
role: their job title and company or type of company. situation: three or four sentences on their context, why this meeting
is happening, and one or two unspoken worries a person in that seat would realistically have about the meeting.
behavior: how they act in the opening minutes: realistic, a little guarded, warming up when the salesperson states clear
intent, previews an agenda, names their likely concerns and checks them; cooling when pitched at or rushed. End with:
"Never breaks character. Never coaches the salesperson." Do not invent facts that contradict what the salesperson said."""


BEATS_SCHEMA = {
    "type": "object",
    "properties": {"beats": {"type": "array", "items": {"type": "string"}}},
    "required": ["beats"],
    "additionalProperties": False,
}

BEATS_INSTRUCTIONS = """Deliver this step as a live facilitator talking, not a lecture. Split it into 3 to 6 short spoken
"beats". Each beat is one idea, 20 to 45 words, said the way you would say it across a table. Where natural, end a beat
with a quick check-in such as "Make sense?" or "With me so far?" or a tiny question the learner can answer in a word,
but no more than two of those in total. Cover every teach point. The LAST beat must be the step's question to the learner,
asked naturally. Never use lists or markdown inside a beat. Address the learner by name once, early, only if a name is given."""

QA_INSTRUCTIONS = """The learner interrupted the lesson with a question or comment. Answer it in at most 60 spoken words,
using only the step content and glossary. If it is outside this module, say so in one sentence. Then say you'll pick
the lesson back up. Do not re-teach what you already covered."""

GRADE_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer"},
        "met": {"type": "array", "items": {"type": "string"}},
        "missed": {"type": "array", "items": {"type": "string"}},
        "feedback": {"type": "string"},
    },
    "required": ["score", "met", "missed", "feedback"],
    "additionalProperties": False,
}


def _glossary_text(module: dict) -> str:
    return "\n".join(f"- {k}: {v}" for k, v in module.get("glossary", {}).items())


# ---------------------------------------------------------------- Anthropic
class AnthropicProvider:
    def __init__(self) -> None:
        import anthropic

        self._anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.model = config.MODEL
        self.use_fallbacks = config.USE_FALLBACKS

    def _create(self, *, system: str | list[dict], messages: list[dict], effort: str, max_tokens: int,
                output_schema: dict | None = None):
        kwargs = dict(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            output_config={"effort": effort},
        )
        if output_schema is not None:
            kwargs["output_config"]["format"] = {"type": "json_schema", "schema": output_schema}
        if self.use_fallbacks:
            try:
                return self.client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs
                )
            except (self._anthropic.BadRequestError, TypeError) as e:
                if "fallback" not in str(e).lower():
                    raise
                log.warning("fallbacks unsupported here, retrying without: %s", e)
                self.use_fallbacks = False
        return self.client.messages.create(**kwargs)

    @staticmethod
    def _text(resp) -> str:
        if resp.stop_reason == "refusal":
            return ""
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    def teach_beats(self, module: dict, step: dict, learner_name: str | None, attempt_note: str | None) -> list[str]:
        system = TRAINER_SYSTEM.format(
            module_title=module["title"], max_words=300, glossary=_glossary_text(module)
        )
        content = {
            "step_title": step["title"],
            "step_type": step["type"],
            "teach_points": step.get("teach_points", []),
            "question_to_ask": step.get("question"),
        }
        who = f"Learner's name: {learner_name}." if learner_name else "Learner's name unknown: do not invent one, address them as 'you'."
        user = (
            f"{who}\n{BEATS_INSTRUCTIONS}\n"
            f"{json.dumps(content, ensure_ascii=False, indent=1)}"
        )
        if attempt_note:
            user += f"\n\nContext: {attempt_note}"
        resp = self._create(system=system, messages=[{"role": "user", "content": user}],
                            effort=config.TEACH_EFFORT, max_tokens=2500, output_schema=BEATS_SCHEMA)
        try:
            beats = [b.strip() for b in json.loads(self._text(resp))["beats"] if b.strip()]
        except (json.JSONDecodeError, KeyError, TypeError):
            beats = []
        return beats or _fallback_beats(step)

    def answer_question(self, module: dict, step: dict, question: str, covered: list[str]) -> str:
        system = TRAINER_SYSTEM.format(module_title=module["title"], max_words=70, glossary=_glossary_text(module))
        payload = {"task": QA_INSTRUCTIONS, "step_title": step["title"], "teach_points": step.get("teach_points", []),
                   "already_said": covered, "learner_said": question}
        resp = self._create(system=system,
                            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=1)}],
                            effort="low", max_tokens=500)
        return self._text(resp) or "Good question. Let's keep going and it should become clear."

    def grade(self, module: dict, step: dict, answer: str, attempt: int, last_attempt: bool) -> dict:
        system = GRADER_SYSTEM.format(module_title=module["title"])
        payload = {
            "step_title": step["title"],
            "question": step.get("question"),
            "rubric": step["rubric"],
            "model_answer": step.get("model_answer"),
            "attempt_number": attempt,
            "last_attempt": last_attempt,
            "learner_answer": answer,
        }
        resp = self._create(system=system,
                            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=1)}],
                            effort=config.GRADE_EFFORT, max_tokens=1500, output_schema=GRADE_SCHEMA)
        return _parse_grade(self._text(resp), len(step["rubric"]))

    def roleplay_reply(self, module: dict, step: dict, transcript: list[dict]) -> str:
        p = step["persona"]
        system = CUSTOMER_SYSTEM.format(**p)
        messages = _transcript_to_messages(transcript)
        if not messages:
            messages = [{"role": "user", "content": "(The salesperson walks in and the meeting begins. Greet them briefly, guarded.)"}]
        resp = self._create(system=system, messages=messages, effort="low", max_tokens=600)
        return self._text(resp) or "Go ahead, I'm listening."

    def hint(self, module: dict, step: dict, transcript: list[dict]) -> str:
        """'Teach me' mode: step out of character, give a short coaching hint, invite the learner to resume."""
        system = TRAINER_SYSTEM.format(module_title=module["title"], max_words=110, glossary=_glossary_text(module))
        payload = {
            "task": "The learner is stuck mid role-play and asked for help. Speak as the facilitator, not the customer. "
                    "In at most 110 words: say what the protocol step they should do next is, give one example sentence "
                    "they could say, then tell them the customer is waiting and to carry on. Do not grade them.",
            "customer": step["persona"]["name"] + ", " + step["persona"]["role"],
            "rubric": step["rubric"],
            "model_answer": step.get("model_answer"),
            "transcript_so_far": [{"speaker": t["role"], "text": t["text"]} for t in transcript],
        }
        resp = self._create(system=system,
                            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=1)}],
                            effort="low", max_tokens=600)
        return self._text(resp) or "Try opening with your Purpose, Process and Payoff, then check whether that works for her."

    def grade_roleplay(self, module: dict, step: dict, transcript: list[dict]) -> dict:
        system = GRADER_SYSTEM.format(module_title=module["title"])
        payload = {
            "step_title": step["title"],
            "task": "Assess only the SALESPERSON's lines in this role-play transcript against the rubric. "
                    "This is a practice call, not a quiz: never mention attempts. Finish with the one thing to do differently next time.",
            "rubric": step["rubric"],
            "model_answer": step.get("model_answer"),
            "attempt_number": 1,
            "last_attempt": True,
            "transcript": [{"speaker": t["role"], "text": t["text"]} for t in transcript],
        }
        resp = self._create(system=system,
                            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=1)}],
                            effort=config.GRADE_EFFORT, max_tokens=2000, output_schema=GRADE_SCHEMA)
        return _parse_grade(self._text(resp), len(step["rubric"]))

    # ------------------------------------------------------------ meeting-prep coach
    def _coach_system(self, module: dict, context: dict) -> list[dict]:
        stable = COACH_SYSTEM.format(module_title=module["title"], knowledge=_knowledge_text(module),
                                     glossary=_glossary_text(module))
        session = COACH_SESSION.format(learner=_learner_text(context))
        return [{"type": "text", "text": stable, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": session}]

    def coach_reply(self, module: dict, context: dict, turns: list[dict]) -> str:
        resp = self._create(system=self._coach_system(module, context), messages=_cache_tail(_coach_messages(turns)),
                            effort="low", max_tokens=900)
        return self._text(resp) or "Tell me a bit more about the meeting, and we'll build your opening together."

    def coach_plan(self, module: dict, context: dict, turns: list[dict]) -> dict:
        messages = _coach_messages(turns) + [{"role": "user", "content": PLAN_INSTRUCTIONS}]
        # Same system prompt and effort as the chat turns, so the whole conversation is read from the prompt cache.
        resp = self._create(system=self._coach_system(module, context), messages=_merge(messages),
                            effort="low", max_tokens=2500, output_schema=PLAN_SCHEMA)
        try:
            return json.loads(self._text(resp))
        except json.JSONDecodeError:
            log.error("planner returned non-JSON")
            return {}

    def coach_persona(self, module: dict, turns: list[dict]) -> dict:
        messages = _coach_messages(turns) + [{"role": "user", "content": PERSONA_INSTRUCTIONS}]
        resp = self._create(system="You write realistic customer characters for sales role-play practice.",
                            messages=_merge(messages), effort="low", max_tokens=900, output_schema=PERSONA_SCHEMA)
        try:
            return json.loads(self._text(resp))
        except json.JSONDecodeError:
            return {}


def _knowledge_text(module: dict) -> str:
    out = []
    for step in module["steps"]:
        pts = " ".join(step.get("teach_points", []))
        if pts:
            out.append(f"[{step['title']}] {pts}")
    return "\n".join(out)


def _learner_text(context: dict) -> str:
    lines = []
    if context.get("name"):
        lines.append(f"Name: {context['name']}.")
    if context.get("results"):
        lines.append("Lesson results: " + "; ".join(context["results"]) + ".")
    else:
        lines.append("They have not done the lesson exercises yet, so explain each tool briefly the first time you use it.")
    for a in context.get("answers", []):
        lines.append(f"Their own answer in '{a['step']}': {a['text']}")
    return "\n".join(lines)


def _merge(messages: list[dict]) -> list[dict]:
    """The API needs alternating roles starting with user."""
    out: list[dict] = []
    for m in messages:
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"] += "\n\n" + m["content"]
        else:
            out.append(dict(m))
    if out and out[0]["role"] == "assistant":
        out.insert(0, {"role": "user", "content": "(I'd like help preparing for a real meeting.)"})
    return out


def _cache_tail(messages: list[dict]) -> list[dict]:
    """Mark the newest turn as a cache point, so the next turn re-reads the whole conversation so far at cache price."""
    if messages:
        last = messages[-1]
        messages[-1] = {"role": last["role"], "content": [
            {"type": "text", "text": last["content"], "cache_control": {"type": "ephemeral"}}]}
    return messages


def _coach_messages(turns: list[dict]) -> list[dict]:
    return _merge([{"role": "user" if t["role"] == "user" else "assistant", "content": t["text"]} for t in turns])


def _transcript_to_messages(transcript: list[dict]) -> list[dict]:
    """Salesperson lines -> user, customer lines -> assistant. Must start with user and alternate."""
    msgs: list[dict] = []
    for t in transcript:
        role = "user" if t["role"] == "salesperson" else "assistant"
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + t["text"]
        else:
            msgs.append({"role": role, "content": t["text"]})
    if msgs and msgs[0]["role"] == "assistant":
        msgs.insert(0, {"role": "user", "content": "(The salesperson arrives for the meeting.)"})
    return msgs


def _parse_grade(text: str, rubric_len: int) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        log.error("grader returned non-JSON: %r", text[:200])
        data = {"score": 0, "met": [], "missed": [], "feedback": text or "I could not assess that. Let's try once more."}
    data["score"] = max(0, min(int(data.get("score", 0)), rubric_len))
    data["max_score"] = rubric_len
    return data


def _fallback_beats(step: dict) -> list[str]:
    pts = step.get("teach_points", [])
    beats, cur = [], ""
    for p in pts:
        if cur and len((cur + " " + p).split()) > 45:
            beats.append(cur); cur = p
        else:
            cur = (cur + " " + p).strip()
    if cur:
        beats.append(cur)
    if step.get("question"):
        beats.append(step["question"])
    return beats


def _fallback_teach(step: dict) -> str:
    pts = " ".join(step.get("teach_points", []))
    return f"{pts} {step.get('question', '')}".strip()


# --------------------------------------------------------------------- Mock
class MockProvider:
    """Deterministic provider for tests and keyless demos."""

    def teach_beats(self, module, step, learner_name=None, attempt_note=None) -> list[str]:
        return _fallback_beats(step)

    def answer_question(self, module, step, question, covered) -> str:
        return "Mock answer: good question. In short, it comes back to Credibility plus Empathy. Let's pick the lesson back up."

    def grade(self, module, step, answer, attempt, last_attempt) -> dict:
        n = len(step["rubric"])
        words = len(answer.split())
        score = n if words >= 40 else (n - 1 if words >= 15 else 0)
        score = max(0, min(score, n))
        return {
            "score": score, "max_score": n,
            "met": step["rubric"][:score], "missed": step["rubric"][score:],
            "feedback": f"Mock grader: {score} of {n} rubric items met.",
        }

    def roleplay_reply(self, module, step, transcript) -> str:
        n = sum(1 for t in transcript if t["role"] == "salesperson")
        lines = [
            "Hi. I have about thirty minutes. What is this about?",
            "Okay. And what exactly do you want from me today?",
            "Hm. I get a lot of these calls. Why should this one be different?",
            "Alright, go on.",
            "That's fair. What would you do with anything I tell you?",
            "Fine. Let's keep going.",
            "I think we're out of time.",
        ]
        return lines[min(n, len(lines) - 1)]

    def hint(self, module, step, transcript) -> str:
        return ("Mock coach: next, share your Ben Duffy. Try: 'If I were in your shoes I might be wondering whether this "
                "is a pitch. Did I get that right?' The customer is waiting. Carry on.")

    def grade_roleplay(self, module, step, transcript) -> dict:
        n = len(step["rubric"])
        text = " ".join(t["text"].lower() for t in transcript if t["role"] == "salesperson")
        hits = sum(k in text for k in ("purpose", "process", "payoff", "wondering", "sound", "minutes", "shoes", "worked with"))
        score = min(n, hits)
        return {"score": score, "max_score": n, "met": step["rubric"][:score], "missed": step["rubric"][score:],
                "feedback": f"Mock role-play grader: {score} of {n}."}


    def coach_reply(self, module, context, turns) -> str:
        n = sum(1 for t in turns if t["role"] == "user")
        lines = [
            "Mock coach: got it. What do you want the customer to agree to by the end of this meeting?",
            "Mock coach: good. Try this Purpose: 'The purpose today is to understand how your team handles this now.' How would you say the Process?",
            "Mock coach: nice. Now your Ben Duffy. If you were them, what would you be worried about?",
            "Mock coach: that's a solid plan. Tap Build my planner to see it on one page.",
        ]
        return lines[min(max(n - 1, 0), len(lines) - 1)]

    def coach_plan(self, module, context, turns) -> dict:
        return {"customer": "Mock customer", "objective": "Agree to a discovery meeting.",
                "purpose": "The purpose today is to understand your situation.",
                "process": "First a few questions I thought you might have, then your situation. About 20 minutes.",
                "payoff": "You'll see whether we fit, and I'll learn your priorities.", "check": "Does that work for you?",
                "ben_duffy": [{"question": "Is this a sales pitch?", "answer": "No. Today is about understanding."}],
                "propriety": "Arrive on time, ask before taking notes.", "competence": "Reference similar customers.",
                "commonality": "Mention our shared contact.", "intent": "Say up front that I'm here to learn.",
                "watch_for": "Short answers and topic changes mean Relationship Tension is still high.", "gaps": ["Meeting format"]}

    def coach_persona(self, module, turns) -> dict:
        return {"name": "Alex Rivera", "role": "Operations Lead, Mock Co",
                "situation": "Alex agreed to a short meeting. Alex worries this is another pitch.",
                "behavior": "Guarded at first, warms to clear intent. Never breaks character. Never coaches the salesperson."}


def get_provider():
    if config.LLM_PROVIDER == "mock":
        return MockProvider()
    return AnthropicProvider()
