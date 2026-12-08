"""Recognize structured extension replies in verified Hostaway conversations."""
import re
from datetime import date, timedelta


PROMPT_INSTRUCTION = "Please reply with just one number so we can record your answer."
DATE_INSTRUCTION = "Please reply with EXTEND followed by your requested checkout date"


def numbered_prompt(property_name, checkout, *, undecided_followup=False):
    if undecided_followup:
        question = (
            f"Hi! When we last checked in, you were still deciding whether you might need to stay "
            f"longer at our {property_name} home. You’re scheduled to check out on {checkout:%B %d}. "
            "Has anything changed since we last asked?"
        )
        planning_note = (
            "\n\nIf you’re still unsure, you can reply 2 and then send a separate message with the "
            "latest date you might need to check out. An estimate is fine. That gives us a date "
            "to work with so we can try to hold the extra nights for you."
        )
    else:
        question = (
            f"Hi! You’re scheduled to check out of our {property_name} home on {checkout:%B %d}. "
            "Do you think you’ll need to stay longer?"
        )
        planning_note = ""
    return (
        f"{question}\n\n"
        f"This is an automated message. {PROMPT_INSTRUCTION}\n\n"
        "1 — Yes, I want to stay longer.\n"
        "2 — I’m still deciding.\n"
        "3 — I’ll check out as scheduled."
        f"{planning_note}"
    )


def date_prompt(checkout):
    example = checkout + timedelta(days=14)
    return (
        "What date would you like to check out? This is an automated message. "
        f"{DATE_INSTRUCTION} in MM/DD/YYYY format.\n\n"
        f"For example, if you’d like to check out on {example:%B %d, %Y}, "
        f"reply EXTEND {example:%m/%d/%Y}.\n\n"
        "We’ll check your requested dates and do our best to keep them available for you."
    )


def read_structured_reply(thread, checkout):
    """Accept a number or date only when the corresponding prompt is open."""
    stage = None
    reply = None
    prompts = []
    for mid, (stamp, incoming, body) in thread.items():
        if not incoming:
            if PROMPT_INSTRUCTION in body and f" on {checkout:%B %d}." in body:
                stage = "number"
                prompts.append(stamp)
            elif DATE_INSTRUCTION in body and reply and reply["choice"] == "1":
                stage = "date"
            continue
        answer = body.strip()
        if stage == "number" and answer in ("1", "2", "3"):
            reply = {"id": mid, "choice": answer, "at": stamp}
            if answer != "1":
                stage = None
        elif stage == "date":
            match = re.fullmatch(r"EXTEND ([0-9]{1,2})/([0-9]{1,2})/([0-9]{4})", answer, re.IGNORECASE)
            if match:
                month, day, year = map(int, match.groups())
                try:
                    end = date(year, month, day)
                except ValueError:
                    continue
                if end > checkout:
                    reply = {"id": mid, "choice": "1", "at": stamp, "end": end}
    return reply, stage, prompts
