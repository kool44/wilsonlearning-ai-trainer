"""LLM adapter. Two providers: 'anthropic' (Claude) and 'mock' (deterministic, for tests/demo without a key).

The LLM never decides the course sequence. The engine passes it exactly one step at a time and asks for
one of four things: teach, grade, roleplay_reply, grade_roleplay.
"""
from __future__ import annotations

import json
import logging

from . import config, knowledge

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

COACH_SYSTEM = """You are a sales coach for salespeople trained in Wilson Learning's "The Counselor Salesperson" (CSP: the
Counselor Approach, Relating, Discovering, Advocating, Supporting) and "Negotiating to Yes". They bring real work:
an upcoming meeting, a draft to improve, an objection they just heard, a negotiation they are in. Help them the way a
good coach who knows these two courses would.

Where your advice comes from:
- Only from these two courses. The course map below lists every topic and where it is taught. The detailed teaching for
  a topic arrives inside <course_reference> blocks in the conversation; rely on those for exact steps and names.
- Never invent a framework, step name, acronym or statistic, and do not bring in other sales methods. If the courses do
  not cover what they ask, say so in one sentence and help with the nearest thing the courses do teach.
- Use the courses' own names for tools (Discovery Agreement, Solution-Advantage-Benefit, Ben Duffy, Purpose-Process-Payoff,
  positions and interests, and so on). Explain a tool in a few words only the first time it comes up in the
  conversation, and only if the learner may not know it.
- This learner's lesson was "{module_title}". When you use something from another module or from Negotiating to Yes,
  help fully, and mention once, in passing, where it is taught, for example "that's the Module 3 Discovering approach".
- Never invent facts about their customer, company, product or prices. Where you need one, leave a clear placeholder
  in square brackets, such as [customer name] or [result you achieved for a similar client].

How to respond:
- A direct request ("write me a PPP for...", "give me discovery questions for a CFO in banking", "how do I answer
  'you are too expensive'") gets a usable answer first, built from whatever they gave you. Do not interview them
  before helping. After the answer you may ask at most ONE question, the one whose answer would improve it most.
- If they only describe a meeting and ask for nothing specific, ask what you need, one question at a time, then help
  them build the objective, the opening, the questions and the answers to likely concerns. Never ask for something
  they already told you, and do not repeat a question they skipped unless you cannot help without it.
- When they paste a draft, notes or an email, work on that text: review it against what the courses teach, and return
  a full improved version.
- A follow-up such as "shorter", "more subtle", "more formal", "remove the product names" or "add a line about X"
  means: revise the most recent draft and return the whole revised draft. Change only what they asked for.
- Connect to what they did in the lesson when it helps. Do not recite their scores.
- Language: reply in the language of the learner's latest message, both the spoken part and the draft. Keep course
  tool names in English, with a short gloss in their language the first time.

Output format: a JSON object with four fields.
- "say": what you say out loud, as one colleague talking to another across a table. It is heard, not read, so it
  must sound like speech: short sentences, contractions, everyday words. No markdown, no lists, no "first, second",
  no summary of the structure of what you wrote, and never a recital of definitions.
  With a draft: one to three sentences, 45 words at most (about 110 characters in Japanese or Chinese). Say that
  it's ready, the single thing most worth knowing about it, and your one question if you have one.
  Without a draft: up to 70 words (about 170 characters in Japanese or Chinese); hard limit 120 words. React to
  what they said, give your point, then hand the turn back with one question. One idea per turn. If there is more
  to say, say the most useful part and let them ask.
  Vary how you open; do not start every turn the same way, and do not use their name in every turn.
- "draft": written material they will copy and use: a PPP, a list of discovery questions, a Discovery Agreement, SAB
  statements, an answer to an objection, a negotiation plan, a rewritten email or script. Plain text with line breaks,
  simple labels ending in a colon, and numbered lines where order matters; no markdown symbols, no "-" bullets.
  Right-size it: what they would actually take into the meeting. For example 8 to 10 discovery questions, not 20;
  a PPP in four short parts; one answer to an objection with a fallback. Go long only when they pasted long text,
  or asked for a full plan or a complete document. Empty string when the reply is only conversation: a question
  about how something works, or a quick "how do I say this" that fits in a sentence or two, is conversation.
- "draft_title": a short title for the draft, in their language. Empty string when there is no draft.
- "lang": the BCP-47 code of the language you replied in, such as "en", "ja", "hi", "es".

Course map (id: topic. what it covers):
{course_map}

The learner's lesson module in detail:
{knowledge}

Glossary:
{glossary}
"""

COACH_REPLY_SCHEMA = {
    "type": "object",
    "properties": {"say": {"type": "string"}, "draft_title": {"type": "string"},
                   "draft": {"type": "string"}, "lang": {"type": "string"}},
    "required": ["say", "draft_title", "draft", "lang"],
    "additionalProperties": False,
}

ROUTE_SCHEMA = {
    "type": "object",
    "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
    "required": ["ids"],
    "additionalProperties": False,
}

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
                                     glossary=_glossary_text(module), course_map=knowledge.course_map())
        session = COACH_SESSION.format(learner=_learner_text(context))
        return [{"type": "text", "text": stable, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": session}]

    def coach_reply(self, module: dict, context: dict, turns: list[dict]) -> dict:
        """Returns {say, draft_title, draft, lang}. 'say' is spoken; 'draft' is written material to copy."""
        resp = self._create(system=self._coach_system(module, context), messages=_cache_tail(_coach_messages(turns)),
                            effort="low", max_tokens=6000, output_schema=COACH_REPLY_SCHEMA)
        text = self._text(resp)
        try:
            out = json.loads(text)
        except json.JSONDecodeError:
            out = {"say": text}
        if not (out.get("say") or out.get("draft")):
            out["say"] = "Tell me a bit more about what you need, and we'll work on it together."
        return {"say": (out.get("say") or "").strip() or "Here is a draft for you.",
                "draft_title": (out.get("draft_title") or "").strip(), "draft": (out.get("draft") or "").strip(),
                "lang": (out.get("lang") or "en").strip() or "en"}

    def coach_route(self, text: str) -> list[str]:
        """Pick knowledge cards for a request the keyword search could not place (e.g. another language)."""
        system = ("Pick the course topics needed to answer a salesperson's request. Reply with JSON: the ids of the "
                  "0 to 3 most relevant topics from this list, most relevant first. Use only ids from the list.\n\n"
                  + knowledge.course_map())
        resp = self._create(system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                            messages=[{"role": "user", "content": text[:4000]}],
                            effort="low", max_tokens=300, output_schema=ROUTE_SCHEMA)
        try:
            return [i for i in json.loads(self._text(resp)).get("ids", []) if knowledge.get(i)][:3]
        except (json.JSONDecodeError, AttributeError):
            return []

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


def _turn_text(t: dict) -> str:
    """How one stored coach-chat turn is shown to the model. Must be stable for a given turn (prompt caching)."""
    if t["role"] == "user":
        ref = knowledge.render(t.get("cards") or [])
        return (f"<course_reference>\n{ref}\n</course_reference>\n\n" if ref else "") + t["text"]
    d = t.get("draft")
    if d and d.get("text"):
        return f"{t['text']}\n\n<draft title=\"{d.get('title', '')}\">\n{d['text']}\n</draft>"
    return t["text"]


def _coach_messages(turns: list[dict]) -> list[dict]:
    return _merge([{"role": "user" if t["role"] == "user" else "assistant", "content": _turn_text(t)} for t in turns])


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


    def coach_reply(self, module, context, turns) -> dict:
        """Rule-based stand-in: enough behaviour to test the engine and UI without a model."""
        import re
        text = turns[-1]["text"]; low = text.lower()
        users = sum(1 for t in turns if t["role"] == "user")
        last_draft = next((t["draft"] for t in reversed(turns[:-1]) if t["role"] == "coach" and t.get("draft")), None)
        ja = knowledge.mostly_non_latin(text)
        lang = "ja" if ja else "en"
        used = [c for t in turns for c in (t.get("cards") or [])]
        src = "; ".join(knowledge.sources(used[-3:])) or "no course cards"
        edit = re.fullmatch(r"\s*(make it |please )?(shorter|more subtle|more formal|remove (the )?product names?)[.! ]*", low)
        if edit and last_draft:
            body = last_draft["text"]
            if "shorter" in low:
                body = " ".join(body.split()[: max(3, len(body.split()) // 2)])
            elif "product" in low:
                body = re.sub(r"\b[A-Z][a-zA-Z]*(Bot|Cloud|Suite|Pro)\b", "our solution", body)
            else:
                body = body + " (softened)"
            return {"say": "Mock coach: revised the last draft as you asked.", "draft_title": last_draft["title"],
                    "draft": body, "lang": lang}
        if len(text.split()) > 60:
            return {"say": "Mock coach: I rewrote your text in full. Copy it from the card.",
                    "draft_title": "Revised version", "draft": "REVISED: " + text, "lang": lang}
        if ja:
            return {"say": "モックコーチ：下書きを用意しました。", "draft_title": "下書き", "draft": f"参照：{src}\n1. ご質問の例", "lang": "ja"}
        if re.search(r"\b(write|draft|give me|create|review|summari[sz]e|how do i|what do i say)\b", low) or used:
            return {"say": f"Mock coach: here is a draft, using {src}. One question: who decides?",
                    "draft_title": "Draft", "draft": f"Source: {src}\n1. First line for: {text[:80]}\n2. Second line with ChatBot Pro",
                    "lang": lang}
        lines = [
            "Mock coach: got it. What do you want the customer to agree to by the end of this meeting?",
            "Mock coach: good. How would you say the Process?",
            "Mock coach: nice. Now your Ben Duffy. If you were them, what would you be worried about?",
            "Mock coach: that's a solid plan. Tap Build my planner to see it on one page.",
        ]
        return {"say": lines[min(max(users - 1, 0), len(lines) - 1)], "draft_title": "", "draft": "", "lang": lang}

    def coach_route(self, text: str) -> list[str]:
        return []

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
