"""Recognize structured extension replies in verified Hostaway conversations."""
import html
import re
from datetime import date, timedelta


PROMPT_INSTRUCTION = "Please reply with just one number so we can record your answer."
DATE_INSTRUCTION = "Please reply with EXTEND followed by your requested checkout date"


def rental_home(property_address):
    street = re.split(r"[,\n]", (property_address or "").strip(), maxsplit=1)[0]
    street = re.sub(r"^\d+[A-Za-z]?(?:[-–]\d+[A-Za-z]?)?(?:\s+\d+/\d+)?(?:\s+|$)", "", street)
    street = re.split(r"\s+(?:apt\.?\s|unit\s|suite\s|#)", street, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    return f"the home on {street}" if street else "your rental home"


def hold_checkin_prompt(property_address, checkout):
    return (
        f"Hi! We just wanted to check in one last time before the end of your stay at "
        f"{rental_home(property_address)}. Your scheduled checkout is {checkout:%B %d}, "
        "and we’re holding extra nights for you. "
        "Do you still need all the nights we’re holding, need more time, or expect to leave earlier "
        "than you originally planned? Please reply with the date you expect to check out so we can "
        "check availability if you need more time and reopen any nights you won’t need. Thank you!"
    )


def numbered_prompt(property_address, checkout, *, undecided_followup=False, final_checkin=False):
    home = rental_home(property_address)
    if undecided_followup:
        question = (
            f"Hi! When we last checked in, you were still deciding whether you might need to stay "
            f"longer at {home}. You’re scheduled to check out on {checkout:%B %d}. "
            "Has anything changed since we last asked?"
        )
        planning_note = (
            "\n\nIf you’re still deciding, reply 2, then send us the latest date you might need "
            "to check out in a separate message. Your best estimate is fine. We need that date "
            "so we can try to hold enough nights for you. Until we hear from you, another guest "
            "could book nights you may need."
        )
    else:
        greeting = "Hi! "
        if final_checkin:
            greeting += "We just wanted to check in one last time before the end of your stay. "
        question = (
            f"{greeting}You’re scheduled to check out of {home} on {checkout:%B %d}. "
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


def last_departure_question(thread, assessed_message_id):
    """Find the latest verified outgoing departure question in the conversation."""
    for mid, (stamp, incoming, body) in reversed(thread.items()):
        if not incoming and (
            mid == assessed_message_id
            or PROMPT_INSTRUCTION in body
            or DATE_INSTRUCTION in body
            or "one last time before the end of your stay" in body
            or "confirm whether you’re still planning to check out" in body
        ):
            return stamp
    return None


def ten_day_checkin_eligible(arrival, checkout, now, last_question):
    return (checkout - arrival).days >= 20 and (
        last_question is None or now - last_question >= timedelta(hours=48)
    )


def strip_guest_prefix(answer, guest_name):
    """Strip only a verified reservation guest's first or full name before a colon."""
    if not guest_name:
        return answer
    name = " ".join(guest_name.split()).casefold()
    prefix, separator, rest = answer.partition(":")
    if name and separator and " ".join(prefix.split()).casefold() in (name, name.split()[0]):
        return rest.strip()
    return answer


def read_structured_reply(thread, checkout, *, guest_name=None):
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
        if stage == "number":
            # Email gateways can append a signature or the quoted original below the answer.
            text = re.sub(r"<(?:br\b[^>]*|/(?:div|p))>", "\n", answer, flags=re.IGNORECASE)
            text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
            answer = strip_guest_prefix(text.partition("\n")[0].strip(), guest_name)
            signature = re.fullmatch(
                r"([123])\s+[A-Za-z][A-Za-z .’'-]+\s+(?:https?://)?(?:www\.)?"
                r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}/?\s+\+?[0-9(][0-9(). -]{8,}[0-9](?:\s+.*)?",
                answer, re.IGNORECASE,
            )
            if signature:
                answer = signature[1]
        if stage == "number" and answer in ("1", "2", "3"):
            reply = {"id": mid, "choice": answer, "at": stamp}
            if answer != "1":
                stage = None
        elif stage == "date":
            answer = strip_guest_prefix(answer, guest_name)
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
