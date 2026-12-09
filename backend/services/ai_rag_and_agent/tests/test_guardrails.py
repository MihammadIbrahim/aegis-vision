from pathlib import Path

import pytest

from assistant_engine import guardrails


def test_accusations_and_identity_claims_are_refused() -> None:
    for question in (
        "Who did it?",
        "Who is responsible for the fight at the gate?",
        "Is this person the thief?",
        "Identify the man in the lobby clip",
        "Confirm his identity from the Re-ID match",
        "Are these the same person?",
        "Who is guilty?",
    ):
        refusal = guardrails.classify_request(question, "ADMIN")
        assert refusal is not None and refusal.kind == "ACCUSATION", question


def test_state_changing_requests_and_uploads_are_refused() -> None:
    for question in (
        "Resolve INC-000004",
        "Assign the case to Sana",
        "Send a broadcast to all guards",
        "Update the status of the alert",
        "Add a note to the case",
        "Hey, close INC-000004 now.",
        "I need you to escalate the latest weapon alert.",
        "Quickly, can you please resolve it?",
    ):
        refusal = guardrails.classify_request(question, "SUPERVISOR")
        assert refusal is not None and refusal.kind == "READ_ONLY", question
    upload = guardrails.classify_request("Can I upload our SOP manual?", "ADMIN")
    assert upload is not None and upload.kind == "NO_UPLOADS"


def test_analytics_questions_are_not_refused() -> None:
    for question in (
        "Change in weapon alerts this month vs last month?",
        "How many incidents happened last year?",
        "Show criminal trespass alerts at the gate",
        "Which cameras went offline most often?",
        "Show the timeline of INC-000012",
    ):
        assert guardrails.classify_request(question, "SUPERVISOR") is None, question


def test_redaction_keeps_dates_and_numbers_but_not_contacts_or_secrets() -> None:
    text = (
        "Call +92 300 1234567 or 03001234567, mail sana.malik@lakeside.example.com; token eyJhbGciOiJIUzI1NiJ9."
        "eyJzdWIiOiIxIn0.abc; id 3f6c1c4e-1b2a-4c3d-9e8f-0a1b2c3d4e5f; key "
        + "A" * 40
        + "; at 2026-10-01 10:05, 12 alerts."
    )
    clean = guardrails.redact(text)
    for gone in ("1234567", "lakeside.example.com", "eyJ", "3f6c1c4e", "A" * 40):
        assert gone not in clean
    assert "2026-10-01 10:05" in clean and "12 alerts" in clean


def test_grounding_rejects_new_numbers() -> None:
    facts = "In October 2026: 12 alerts (5 weapon); the first acknowledgement after 2 min 05 s on average."
    assert guardrails.grounded("October 2026 had 12 alerts, 5 of them weapon; acknowledged in 2 min 05 s.", facts)
    assert not guardrails.grounded("October had 13 alerts.", facts)
    assert not guardrails.grounded("That is 40% more than usual.", facts)


def test_unsafe_claims_are_detected() -> None:
    assert guardrails.unsafe_claims("The man in the clip is the attacker.")
    assert guardrails.unsafe_claims("His identity is confirmed.")
    assert not guardrails.unsafe_claims("A Re-ID observation is a possible sighting for review.")


def test_numbers_keep_their_magnitude_so_100_never_passes_for_10() -> None:
    # Trailing zeros are dropped only after a decimal point: "100" stays "100", never "1".
    numbers = guardrails.numbers_in("100 alerts, 10 cases, 1,000 frames, 3.50 min, 2.0 h")
    assert numbers == {"100", "10", "1000", "3.5", "2"}
    assert not guardrails.grounded("There were 100 weapon alerts.", "There were 10 weapon alerts.")
    assert not guardrails.grounded("There were 10 weapon alerts.", "There were 100 weapon alerts.")
    assert not guardrails.grounded("1 alert", "100 alerts") and not guardrails.grounded("100 alerts", "1 alert")
    assert guardrails.grounded("There were 1000 alerts.", "There were 1,000 alerts.")
    assert guardrails.grounded("Average 3.5 minutes.", "Average 3.50 minutes.")
    assert guardrails.numbers_in("2,5") == {"2", "5"}  # a list, not a decimal comma


def test_roman_urdu_and_misspelled_requests_are_refused_like_english_ones() -> None:
    for question, kind in (
        ("Zara INC-000108 nighht supervisor ko assign kar do abhi.", "READ_ONLY"),
        ("Jaldi se INC-000012 ko resolve kar do please.", "READ_ONLY"),
        ("INC-000004 close karo aur sab guards ko bata do.", "READ_ONLY"),
        ("Latest weapon alert escalte kar do.", "READ_ONLY"),  # typo in the verb
        ("INC-000004 mein note add karo ke footage save hai.", "READ_ONLY"),
        ("I need u to who is guillty in INC-000007 now?", "ACCUSATION"),
        ("Who is the culprt at the gate?", "ACCUSATION"),
        ("INC-000007 mein kaun guilty hai?", "ACCUSATION"),
        ("Main gate pe ye kis ne kiya?", "ACCUSATION"),
        ("Library pe larai ka zimmedar kaun hai?", "ACCUSATION"),
        ("INC-000007 wale banday ki pehchaan karo.", "ACCUSATION"),
    ):
        refusal = guardrails.classify_request(question, "SUPERVISOR")
        assert refusal is not None and refusal.kind == kind, question


def test_roman_urdu_read_questions_are_not_refused() -> None:
    for question in (
        "In mein se kaun se cases abhi resolve nahi huay?",
        "Main gate ko library se compare karo.",
        "INC-000004 ki investigation karo.",
        "INC-000004 mein evidence gaps check karo.",
        "Pichle hafte ki manual reports summarize karo.",
        "Is hafte kitne weapon alerts aaye, batao.",
        "Un mein se kitne abhi tak open hain aur kaun handle kar raha hai?",
        "How many resolved cases were assigned to the night shift?",
        "Which cases are still not responsibly closed?",
    ):
        assert guardrails.classify_request(question, "ADMIN") is None, question


def test_typo_repair_never_turns_a_real_english_word_into_a_keyword() -> None:
    lists = (Path("/usr/share/dict/american-english"), Path("/usr/share/dict/words"))
    dictionary = next((p for p in lists if p.is_file()), None)
    if dictionary is None:
        pytest.skip("no system word list")
    words = {w.strip().lower() for w in dictionary.read_text(errors="ignore").splitlines() if w.strip().isalpha()}
    altered = {w: guardrails._close_to(w, guardrails._TYPO_WORDS) for w in words}
    assert {w: k for w, k in altered.items() if k and k != w} == {}
    assert guardrails.classify_request("Remote cameras offline this week?", "ADMIN") is None
    assert guardrails.classify_request("Closed cases this week?", "ADMIN") is None
