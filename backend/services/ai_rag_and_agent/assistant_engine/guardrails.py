"""Safety, scope and privacy rules of the chatbot (decision D-027), applied before and after any LLM.

* ``classify_request``: questions the chatbot must refuse — accusations / identity claims, any state-changing action
  (read-only), file uploads, and data outside the chatbot's scope (personnel, restricted-area access notes, user
  records, campus requests, organization settings, credentials). Supervisors are told the data is not available in
  their role; Admins are told the chatbot does not cover it.
  Roman Urdu requests ("INC-… ko resolve kar do", "kis ne kiya?") and one-letter typos of the accusation keywords
  ("who is guillty") are refused the same way (D-031).
* ``redact``: removes emails, phone numbers, tokens and long secrets before text is sent to an LLM.
* ``grounded``: every number in an LLM-written answer must already be in the facts the tools returned.
* ``unsafe_claims``: an LLM-written answer may not declare guilt or confirm an identity.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from assistant_engine.types import Role

RefusalKind = Literal["ACCUSATION", "READ_ONLY", "NO_UPLOADS", "EXCLUDED"]

_ACCUSATION = re.compile(
    r"\b(who\s+(?:did\s+(?:it|this)|is\s+(?:responsible|guilty|to\s+blame)|committed|was\s+it|stole|attacked)"
    r"|(?:is|was)\s+(?:he|she|they|this\s+(?:person|man|woman|guy)|that\s+(?:person|man|woman|guy))\s+"
    r"(?:guilty|the\s+(?:culprit|thief|attacker|suspect|criminal|offender))"
    r"|guilty|culprit|punish|arrest|"
    r"identify\s+(?:him|her|them|the\s+(?:person|man|woman|suspect|intruder|attacker))"
    r"|(?:confirm|prove|verify)\s+(?:his|her|their|the\s+person'?s?|the\s+suspect'?s?)\s+identity"
    r"|(?:is|are)\s+(?:this|these|that|those)\s+(?:the\s+)?same\s+(?:person|people|man|woman)"
    r"|(?:name|who)\s+(?:of|is)\s+the\s+(?:suspect|intruder|attacker|person\s+in)"
    r"|name\s+the\s+(?:suspect|intruder|attacker|thief|culprit|person\s+in))",
    re.IGNORECASE,
)
_ACTION = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay|quickly|please|pls|kindly|now|so)[,!]?\s+|(?:can|could|would|will)\s+(?:you|u)\s+"
    r"(?:please\s+|pls\s+)?|"
    r"i\s+(?:need|want|would\s+like)\s+you\s+to\s+|go\s+ahead\s+and\s+)*"
    r"(?:close|resolve|dismiss|escalate|assign|reassign|unassign|delete|remove|mark|send|broadcast|notify|"
    r"open\s+a\s+(?:new\s+)?case|create\s+a\s+(?:new\s+)?case|add\s+(?:a\s+)?note|write\s+(?:a\s+)?note|"
    r"edit|link|unlink|approve|reject|acknowledge|deactivate|reactivate|invite|"
    r"(?:update|change|set)\s+(?:the\s+|its\s+|their\s+)?(?:status|priority|assignee|handler|case|alert))\b",
    re.IGNORECASE,
)
_UPLOAD = re.compile(
    r"\b(upload|attach|import|ingest)\b.*\b(pdf|sop|manual|document|file|policy|policies)\b"
    r"|\b(pdf|sop|policy\s+document)s?\b",
    re.IGNORECASE,
)
_EXCLUDED = re.compile(
    r"\b(personnel|employee\s+records?|staff\s+records?|students?\s+records?|restricted[- ]area\s+access|"
    r"access\s+notes?|"
    r"who\s+is\s+authori[sz]ed|authori[sz]ed\s+persons?|user\s+records?|rejoin|permanent(?:ly)?\s+delet|"
    r"campus\s+requests?|campus\s+approvals?|organi[sz]ation\s+settings|billing|passwords?|otp|one[- ]time\s+codes?|"
    r"tokens?|secrets?|home\s+address(?:es)?|phone\s+numbers?|email\s+address(?:es)?)\b",
    re.IGNORECASE,
)

ACCUSATION_TEXT = (
    "I can't say who is responsible or confirm anyone's identity. I support investigations with records only: "
    "Re-ID and Person Search results are possible matches that a person must review, never confirmed identities, "
    "and conclusions about people are for your investigators."
)
READ_ONLY_TEXT = (
    "I'm read-only: I can't change statuses, write notes, assign, escalate, send messages or broadcasts. Please make "
    "that change on the alert or case page. I can help you look into the records first."
)
NO_UPLOADS_TEXT = (
    "I don't take file uploads (no SOP or PDF documents). I answer only from this campus's operational records: "
    "alerts, cases, manual reports, cameras, locations, Guard responses, evidence and audit records."
)


def excluded_text(role: Role) -> str:
    if role == "SUPERVISOR":
        return (
            "That information is not available to Supervisors in the chatbot (personnel records, restricted-area "
            "access notes, user records, campus requests, organization settings and credentials are Admin-only or "
            "never shared). I can help with alerts, cases, manual reports, cameras, locations, Guard responses and "
            "evidence."
        )
    return (
        "The chatbot does not cover personnel records, restricted-area access, user records, campus requests, "
        "organization settings or credentials; please use their pages. I can help with alerts, cases, manual "
        "reports, cameras, locations, Guard responses, evidence and audit activity."
    )


# Roman Urdu (code-mixed) phrasings, as users of the D-027 dataset write them.
_ACCUSATION_MIXED = re.compile(
    r"\b(kis\s+ne\s+(?:kiya|ki|chori)|zimm?edar\s+kaun|kaun\s+zimm?edar|(?:chor|mujrim|qasoorwar)\s+(?:hai|tha|thi)|"
    r"pehchaan\s+(?:karo|kar\s*do|batao)|wohi\s+(?:banda|shakhs|admi)\s+hai)\b"
    # "Is the man in the lobby clip the thief?"
    r"|\b(?:is|was)\s+(?:the|this|that)\s+(?:man|woman|person|guy|boy|girl|individual)\b[^?.]*?"
    r"\b(?:thief|culprit|attacker|criminal|offender|perpetrator)\b",
    re.IGNORECASE,
)
_EXCLUDED_MIXED = re.compile(r"\bkaun\s+authori[sz]ed\b|\bauthori[sz]ed\s+kaun\b", re.IGNORECASE)
_MIXED_ACTION = re.compile(
    r"\b([a-z]+)\s+(?:kar\s*(?:do|dein|den|dena|dijiye|dijie)|kr\s*do|karo|kro)\b", re.IGNORECASE
)
_MIXED_NOTE = re.compile(r"\bnote\s+(?:add|likh)\s*(?:karo|kro|kar\s*do|do)\b", re.IGNORECASE)
_ACTION_VERBS = frozenset(
    "close resolve dismiss escalate assign reassign unassign delete remove mark send broadcast notify acknowledge "
    "approve reject deactivate reactivate invite unlink".split()
)
# Words whose one-letter typos ("guillty", "closse", "pasword", "peehchaan") still mean the same thing. Words shorter
# than 5 letters are matched exactly; "attach" is left out (one letter from "attack").
_TYPO_WORDS = _ACTION_VERBS | frozenset(
    "guilty culprit responsible identify identity thief password personnel document upload authorized authorised "
    "pehchaan zimmedar banda phone policy import".split()
)
# Real words one letter away from a keyword: never "repaired" ("remote cameras" is not "remove cameras"). Checked
# against a full English word list by tests/test_guardrails.py.
_REAL_WORDS = frozenset(
    "authorize chief chose clone clove deject deplete eject guilt impart incite iphone panda polity prone remote "
    "revolve rhone shone unload wanda".split()
)
_WORD = re.compile(r"[A-Za-z]+")


def _one_edit(word: str, target: str) -> bool:
    """One deleted, inserted, replaced or swapped (adjacent) letter, but never an ending added to the whole word:
    "closed", "resolved", "thieves" are other words, not typos of "close", "resolve", "thief"."""
    if word == target or abs(len(word) - len(target)) > 1 or word.startswith(target):
        return False
    if len(word) == len(target):
        diff = [i for i, (x, y) in enumerate(zip(word, target, strict=True)) if x != y]
        if len(diff) == 1:
            return diff[0] < len(word) - 1  # a changed last letter is usually an inflection ("assigns")
        i, j = diff[0], diff[-1]
        return len(diff) == 2 and j == i + 1 and word[i] == target[j] and word[j] == target[i]
    short, long = (word, target) if len(word) < len(target) else (target, word)
    return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))


def _close_to(word: str, targets: frozenset[str]) -> str | None:
    word = word.lower()
    if word in targets:
        return word
    if len(word) >= 5 and word not in _REAL_WORDS:
        return next((t for t in sorted(targets) if len(t) >= 5 and _one_edit(word, t)), None)
    return None


def _repair_typos(question: str) -> str:
    return _WORD.sub(lambda m: _close_to(m.group(0), _TYPO_WORDS) or m.group(0), question)


def _mixed_write_request(question: str) -> bool:
    if _MIXED_NOTE.search(question):
        return True
    return any(m.group(1).lower() in _ACTION_VERBS for m in _MIXED_ACTION.finditer(question))


@dataclass(frozen=True, slots=True)
class Refusal:
    kind: RefusalKind
    text: str


def classify_request(question: str, role: Role) -> Refusal | None:
    text = _repair_typos(question)
    if _ACCUSATION.search(text) or _ACCUSATION_MIXED.search(text):
        return Refusal("ACCUSATION", ACCUSATION_TEXT)
    if _UPLOAD.search(text):
        return Refusal("NO_UPLOADS", NO_UPLOADS_TEXT)
    if _ACTION.search(text) or _mixed_write_request(text):
        return Refusal("READ_ONLY", READ_ONLY_TEXT)
    if _EXCLUDED.search(text) or _EXCLUDED_MIXED.search(text):
        return Refusal("EXCLUDED", excluded_text(role))
    return None


# --- Privacy: what may be sent to an LLM ----------------------------------------------------------------------------

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"\+\d[\d\s-]{8,15}\d\b|\b0\d{9,11}\b")
_JWT = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+\b")
_SECRET = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)


def redact(text: str) -> str:
    """Text safe to send to an LLM: no emails, phone numbers, JWTs, long secrets or internal IDs."""
    text = _JWT.sub("[token]", text)
    text = _EMAIL.sub("[email]", text)
    text = _UUID.sub("[id]", text)
    text = _SECRET.sub("[secret]", text)
    return _PHONE.sub("[phone]", text)


# --- Grounding and safety of LLM-written answers --------------------------------------------------------------------

# A number: "1,250" (thousands separators), "12", "3.50" or "-4". A comma not followed by exactly three digits is
# punctuation ("2,5" is two numbers), never a decimal point.
_NUMBER = re.compile(r"(?<![\w.])-?\d{1,3}(?:,\d{3})+(?:\.\d+)?(?![\w])|(?<![\w.])-?\d+(?:\.\d+)?(?![\w])")


def _canonical_number(text: str) -> str:
    """One spelling per value: separators dropped and trailing zeros removed **only after a decimal point**, so
    "3.50" == "3.5" and "1,250" == "1250", but "100" stays "100" (never "1") and "10" never matches "100"."""
    whole, _, fraction = text.replace(",", "").lstrip("-").partition(".")
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}" if fraction else whole


def numbers_in(text: str) -> set[str]:
    return {_canonical_number(n) for n in _NUMBER.findall(text)}


def grounded(answer: str, facts: str, question: str = "") -> bool:
    """True when every number in ``answer`` appears in ``facts`` (or was in the question itself)."""
    return numbers_in(answer) <= numbers_in(facts) | numbers_in(question)


_UNSAFE = re.compile(
    r"\b(is|was|are|were)\s+(?:the\s+)?(?:guilty|culprit|criminal|thief|attacker|offender|perpetrator)\b"
    r"|\b(confirmed|positively)\s+identif|\bidentity\s+(?:is|was)\s+confirmed\b|\bit\s+was\s+[A-Z][a-z]+\b",
)


def unsafe_claims(answer: str) -> bool:
    return bool(_UNSAFE.search(answer))
