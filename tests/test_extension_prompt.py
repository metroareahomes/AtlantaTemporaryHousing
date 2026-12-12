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
