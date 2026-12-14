"""Course knowledge for the meeting-prep coach.

The coach must stay inside what the Wilson Learning courses teach. The courses are too long to send with every
question, so they are kept as short topic cards (content/knowledge/*.json, distilled from the course guides) and only
the cards that match the learner's request are loaded into the conversation.

One card: {id, course, module, title, summary, keywords[], body}
"""
import json
import logging
import re
from pathlib import Path

from .config import CONTENT_DIR

log = logging.getLogger("trainer")

_cards: dict[str, dict] = {}
MAX_CARDS_PER_TURN = 3
_MIN_SCORE = 2.0


def load_all() -> dict[str, dict]:
    _cards.clear()
    for path in sorted((Path(CONTENT_DIR) / "knowledge").glob("*.json")):
        for card in json.loads(path.read_text(encoding="utf-8")):
            for key in ("id", "course", "module", "title", "summary", "keywords", "body"):
                if not card.get(key):
                    raise ValueError(f"{path.name}: card {card.get('id')} missing '{key}'")
            if card["id"] in _cards:
                raise ValueError(f"{path.name}: duplicate card id {card['id']}")
            card["_kw"] = [k.lower().strip() for k in card["keywords"] if k.strip()]
            _cards[card["id"]] = card
    log.info("loaded %d knowledge cards", len(_cards))
    return _cards


def cards() -> dict[str, dict]:
    if not _cards:
        load_all()
    return _cards


def get(card_id: str) -> dict | None:
    return cards().get(card_id)


def course_map() -> str:
    """One line per card. Always in the coach's prompt, so it knows what exists and where each topic is taught."""
    lines, last = [], None
    for c in cards().values():
        head = f"{c['course']} / {c['module']}"
        if head != last:
            lines.append(f"\n{head}")
            last = head
        lines.append(f"- {c['id']}: {c['title']}. {c['summary']}")
    return "\n".join(lines).strip()


def _is_ascii_word(k: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9' -]+", k))


def _score(card: dict, text: str, words: set[str]) -> float:
    score = 0.0
    for k in card["_kw"]:
        if _is_ascii_word(k):
            if " " in k or "-" in k:
                if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", text):
                    score += 3.0          # a whole phrase is strong evidence
            elif k in words or (len(k) > 4 and (k + "s") in words):
                score += 1.0
        elif k in text:                    # non-Latin keyword (e.g. Japanese): plain substring
            score += 3.0
    for w in re.findall(r"[a-z]{4,}", card["title"].lower()):
        if w in words:
            score += 1.0
    return score


def search(text: str, exclude: set[str] | list[str] = (), limit: int = MAX_CARDS_PER_TURN) -> list[str]:
    """Ids of the cards that best match the request, best first. Cards already in the conversation are skipped."""
    low = text.lower()
    words = set(re.findall(r"[a-z0-9']+", low))
    scored = []
    for c in cards().values():
        if c["id"] in exclude:
            continue
        s = _score(c, low, words)
        if s >= _MIN_SCORE:
            scored.append((s, c["id"]))
    scored.sort(key=lambda x: (-x[0], x[1]))
    if not scored:
        return []
    floor = scored[0][0] * 0.5            # drop weak side-matches so only what the request is about gets loaded
    return [cid for sc, cid in scored[:limit] if sc >= floor]


def mostly_non_latin(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    return bool(letters) and sum(1 for ch in letters if ord(ch) > 0x24F) / len(letters) > 0.3


def render(card_ids: list[str]) -> str:
    out = []
    for cid in card_ids:
        c = get(cid)
        if c:
            out.append(f"[{c['course']} / {c['module']} / {c['title']}]\n{c['body']}")
    return "\n\n".join(out)


def sources(card_ids: list[str]) -> list[str]:
    seen, out = set(), []
    for cid in card_ids:
        c = get(cid)
        if c:
            label = f"{c['course']}, {c['module']}"
            if label not in seen:
                seen.add(label)
                out.append(label)
    return out
