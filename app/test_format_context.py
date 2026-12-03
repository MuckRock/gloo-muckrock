from .process_request import (
    CONTEXT_MESSAGES,
    RequestContext,
    ThreadMessage,
    enc,
    format_context,
)


def message(text, from_agency=True, date="2026-11-05T12:00:00+00:00"):
    return ThreadMessage(date=date, from_agency=from_agency, text=text)


def test_no_context_sends_nothing():
    assert format_context(None) is None
    assert format_context(RequestContext()) is None
    assert format_context(RequestContext(request_text="  \n ")) is None


def test_prior_status_uses_display_name():
    text = format_context(RequestContext(prior_status="no_docs"))
    assert text == "Request status before this response: No Responsive Documents"


def test_messages_are_labelled_by_sender_and_date():
    text = format_context(
        RequestContext(
            thread=[
                message("Records attached.", date="2026-11-05T12:00:00+00:00"),
                message(
                    "Any update?", from_agency=False, date="2026-10-01T09:00:00+00:00"
                ),
            ]
        )
    )
    assert text == (
        "Earlier messages, newest first:\n"
        "[2026-11-05] Agency: Records attached.\n"
        "[2026-10-01] Requester: Any update?"
    )


def test_only_the_latest_messages_are_sent():
    thread = [message(f"message {i}") for i in range(CONTEXT_MESSAGES + 2)]
    text = format_context(RequestContext(thread=thread))
    assert f"message {CONTEXT_MESSAGES - 1}" in text
    assert f"message {CONTEXT_MESSAGES}" not in text


def test_long_request_is_trimmed():
    text = format_context(RequestContext(request_text="records " * 2000))
    assert text.startswith("Original request:\nrecords")
    assert text.endswith("...")
    assert len(enc.encode(text)) < 300
