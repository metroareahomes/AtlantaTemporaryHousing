from datetime import date, datetime, timedelta, timezone

from app.extension_prompt import date_prompt, numbered_prompt, read_structured_reply


def test_automated_message_and_date_alone_do_not_displace_the_open_prompt():
    checkout = date(2026, 12, 10)
    start = datetime(2026, 12, 6, tzinfo=timezone.utc)
    messages = [
        (False, numbered_prompt("Valley Oaks", checkout)),
        (False, "Here are your Wi-Fi details."),
        (True, "1"),
        (False, date_prompt(checkout)),
        (False, "Trash day is tomorrow."),
        (True, "12/18/2026"),
        (True, "EXTEND 12/18/2026"),
    ]
    thread = {idx: (start + timedelta(minutes=idx), incoming, body)
              for idx, (incoming, body) in enumerate(messages)}
    reply, _, _ = read_structured_reply(dict(list(thread.items())[:-1]), checkout)
    assert reply["choice"] == "1"
    assert "end" not in reply
    reply, _, _ = read_structured_reply(thread, checkout)
    assert reply["end"] == date(2026, 12, 18)


def test_undecided_followup_keeps_the_numbered_reply_open():
    checkout = date(2027, 1, 3)
    start = datetime(2026, 12, 6, tzinfo=timezone.utc)
    initial = numbered_prompt("123 Maple Lane Apt 4, Woodstock, GA", checkout)
    followup = numbered_prompt("123 Maple Lane Apt 4, Woodstock, GA", checkout, undecided_followup=True)
    assert "the home on Maple Lane" in initial
    assert "the home on Maple Lane" in followup
    assert "123" not in followup
    assert "Apt 4" not in followup
    assert "your rental home" in numbered_prompt(None, checkout)
    assert "still deciding whether" in followup
    assert "latest date" in followup
    assert "latest date" not in initial

    thread = {
        1: (start, False, initial),
        2: (start + timedelta(minutes=5), True, "2"),
        3: (start + timedelta(days=2, minutes=5), False, followup),
        4: (start + timedelta(days=2, minutes=10), True, "1"),
    }
    reply, stage, prompts = read_structured_reply(thread, checkout)
    assert reply["choice"] == "1"
    assert stage == "number"
    assert len(prompts) == 2


def test_email_answer_with_flattened_signature():
    checkout = date(2027, 1, 11)
    start = datetime(2026, 12, 12, tzinfo=timezone.utc)
    prompt = (start, False, numbered_prompt("Wright Rd NE", checkout))
    for body in (
        "1 Jane Example www.example.com 404-555-0100 cell (text for fastest response)",
        "<div>1</div><div>Jane Example</div>",
        "1\nJane Example",
    ):
        reply, stage, _ = read_structured_reply({
            1: prompt, 2: (start + timedelta(minutes=1), True, body),
        }, checkout)
        assert reply["choice"] == "1"
        assert stage == "number"

    reply, _, _ = read_structured_reply({
        1: prompt, 2: (start + timedelta(minutes=1), True, "1 more question about checkout"),
    }, checkout)
    assert reply is None


def test_name_prefixed_numbered_replies_require_matching_guest_and_open_prompt():
    checkout = date(2027, 1, 2)
    start = datetime(2026, 12, 23, tzinfo=timezone.utc)
    prompt = (start, False, numbered_prompt("Emerald Willow Drive", checkout, final_checkin=True))
    for choice in ("1", "2", "3"):
        for body in (f"Sara: {choice}", f"SARA ROHR: {choice}", f"<div>Sara: {choice}</div>"):
            message = (start + timedelta(minutes=1), True, body)
            reply, stage, _ = read_structured_reply({1: prompt, 2: message}, checkout, guest_name="Sara Rohr")
            assert reply["choice"] == choice
            assert stage == ("number" if choice == "1" else None)
            assert read_structured_reply({2: message}, checkout, guest_name="Sara Rohr")[0] is None
    for body in ("Room: 1", "Sara: 1 more question", "Sara: 12", "Sara: 1/2", "Sara: 1 or 2"):
        message = (start + timedelta(minutes=1), True, body)
        assert read_structured_reply({1: prompt, 2: message}, checkout, guest_name="Sara Rohr")[0] is None
    assert read_structured_reply({
        1: prompt, 2: (start + timedelta(minutes=1), True, "Sara: 1"),
    }, checkout)[0] is None


def test_name_prefixed_extension_date_after_date_prompt():
    checkout = date(2027, 1, 2)
    start = datetime(2026, 12, 23, tzinfo=timezone.utc)
    thread = {
        1: (start, False, numbered_prompt("Emerald Willow Drive", checkout)),
        2: (start + timedelta(minutes=1), True, "Sara: 1"),
        3: (start + timedelta(minutes=2), False, date_prompt(checkout)),
        4: (start + timedelta(minutes=3), True, "Sara: EXTEND 01/16/2027"),
    }
    reply, stage, _ = read_structured_reply(thread, checkout, guest_name="Sara Rohr")
    assert reply["end"] == date(2027, 1, 16)
    assert stage == "date"
