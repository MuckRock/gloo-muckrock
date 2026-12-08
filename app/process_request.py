# Standard Library
import json
import logging
import os
from collections import defaultdict
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

# Third Party
import tiktoken
from pydantic import BaseModel

try:
    # Django context: app is imported as muckrock.gloo.app
    from ..baml_client.async_client import b
    from ..baml_client.types import (
        FOIARequestData,
        PaymentValidationData,
        RecordsStatus,
        RequestStatus,
    )
except ImportError:
    # Test context: app is a top-level package, use absolute imports
    from baml_client.async_client import b  # type: ignore[no-redef]
    from baml_client.types import (  # type: ignore[no-redef]
        FOIARequestData,
        PaymentValidationData,
        RecordsStatus,
        RequestStatus,
    )


try:
    from ..baml_client.tracing import set_tags, trace
except ImportError:
    from baml_client.tracing import set_tags, trace  # type: ignore[no-redef]


class MRStatus(Enum):
    NO_DOCS = "no_docs"
    PROCESSED = "processed"
    PAYMENT = "payment"
    DONE = "done"
    FIX = "fix"
    ABANDONED = "abandoned"
    APPEALING = "appealing"
    REJECTED = "rejected"
    PARTIAL = "partial"
    INDETERMINATE = "indeterminate"


def map_status_(status: RequestStatus, recordsStatus: RecordsStatus):
    status_mapping = {
        MRStatus.NO_DOCS.value: "",
        MRStatus.PROCESSED.value: "IN_PROGRESS",
        MRStatus.PAYMENT.value: "PAYMENT",
        MRStatus.DONE.value: "DONE",
        MRStatus.FIX.value: "FIX",
        MRStatus.ABANDONED.value: "INDETERMINATE",
        MRStatus.APPEALING.value: "INDETERMINATE",
        MRStatus.REJECTED.value: "REJECTED",
        MRStatus.PARTIAL.value: "PARTIAL",
    }
    return status_mapping.get(status, "INDETERMINATE")


def map_status(data: FOIARequestData) -> MRStatus:
    both = (data.requestStatus, data.recordsStatus)
    req = data.requestStatus

    if both == (RequestStatus.REQUEST_COMPLETED, RecordsStatus.NO_RECORDS_FOUND):
        return MRStatus.NO_DOCS
    elif both == (RequestStatus.REQUEST_COMPLETED, RecordsStatus.RECORDS_FOUND):
        return MRStatus.DONE
    elif both == (RequestStatus.REQUEST_COMPLETED, RecordsStatus.NOT_APPLICABLE):
        return MRStatus.DONE
    elif both == (RequestStatus.IN_PROGRESS, RecordsStatus.MORE_RECORDS_PENDING):
        return MRStatus.PARTIAL
    elif both == (RequestStatus.IN_PROGRESS, RecordsStatus.RECORDS_FOUND):
        return MRStatus.PARTIAL
    elif req == RequestStatus.IN_PROGRESS:
        return MRStatus.PROCESSED
    elif req == RequestStatus.PAYMENT_REQUIRED:
        return MRStatus.PAYMENT
    elif req == RequestStatus.FIX_REQUIRED:
        return MRStatus.FIX
    elif req == RequestStatus.REQUEST_REJECTED:
        return MRStatus.REJECTED
    else:
        return MRStatus.INDETERMINATE


class ExpectedOutput(BaseModel):
    status: RequestStatus
    recordsStatus: RecordsStatus


def expected_gloo_statuses(mrStatus: MRStatus) -> ExpectedOutput:
    status_mapping = {
        MRStatus.NO_DOCS: (
            RequestStatus.REQUEST_COMPLETED,
            RecordsStatus.NO_RECORDS_FOUND,
        ),
        MRStatus.PROCESSED: (
            RequestStatus.IN_PROGRESS,
            RecordsStatus.NOT_APPLICABLE,
        ),
        MRStatus.PAYMENT: (
            RequestStatus.PAYMENT_REQUIRED,
            RecordsStatus.NOT_APPLICABLE,
        ),
        MRStatus.DONE: (
            RequestStatus.REQUEST_COMPLETED,
            RecordsStatus.RECORDS_FOUND,
        ),
        MRStatus.FIX: (RequestStatus.FIX_REQUIRED, RecordsStatus.NOT_APPLICABLE),
        MRStatus.ABANDONED: (
            RequestStatus.INDETERMINATE,
            RecordsStatus.NOT_APPLICABLE,
        ),
        MRStatus.APPEALING: (
            RequestStatus.IN_PROGRESS,
            RecordsStatus.NOT_APPLICABLE,
        ),
        MRStatus.REJECTED: (
            RequestStatus.REQUEST_REJECTED,
            RecordsStatus.NOT_APPLICABLE,
        ),
        MRStatus.PARTIAL: (
            RequestStatus.IN_PROGRESS,
            RecordsStatus.MORE_RECORDS_PENDING,
        ),
    }
    status, records_status = status_mapping.get(
        mrStatus, (RequestStatus.INDETERMINATE, RecordsStatus.NOT_APPLICABLE)
    )
    return ExpectedOutput(status=status, recordsStatus=records_status)


enc = tiktoken.encoding_for_model("gpt-4")

# MuckRock's display names, which match the wording staff and agencies use
STATUS_NAMES = {
    "submitted": "Processing",
    "ack": "Awaiting Acknowledgement",
    "processed": "Awaiting Response",
    "appealing": "Awaiting Appeal",
    "fix": "Fix Required",
    "payment": "Payment Required",
    "lawsuit": "In Litigation",
    "rejected": "Rejected",
    "no_docs": "No Responsive Documents",
    "done": "Completed",
    "partial": "Partially Completed",
    "abandoned": "Withdrawn",
    "consolidated": "Consolidated",
}
CONTEXT_MESSAGES = 4
CONTEXT_MESSAGE_TOKENS = 250


class ThreadMessage(BaseModel):
    date: str
    from_agency: bool
    text: str


class RequestContext(BaseModel):
    """What was known about the request before the latest response"""

    prior_status: Optional[str] = None
    request_text: str = ""
    # newest first
    thread: List[ThreadMessage] = []


def trim(text: str, max_tokens: int) -> str:
    tokens = enc.encode(text)
    ellipsis_tokens = enc.encode("...")
    if len(tokens) > max_tokens:
        tokens = tokens[: max_tokens - len(ellipsis_tokens)] + ellipsis_tokens
    return enc.decode(tokens)


def format_context(context: Optional[RequestContext]) -> Optional[str]:
    """The context as prompt text, or None if there is nothing to add"""
    if context is None:
        return None
    parts = []
    if context.prior_status:
        name = STATUS_NAMES.get(context.prior_status, context.prior_status)
        parts.append(f"Request status before this response: {name}")
    request = " ".join(context.request_text.split())
    if request:
        parts.append(f"Original request:\n{trim(request, CONTEXT_MESSAGE_TOKENS)}")
    # the original request is often also the oldest message; send it once
    thread = [m for m in context.thread if " ".join(m.text.split()) != request]
    if thread:
        lines = ["Earlier messages, newest first:"]
        for message in thread[:CONTEXT_MESSAGES]:
            sender = "Agency" if message.from_agency else "Requester"
            text = trim(" ".join(message.text.split()), CONTEXT_MESSAGE_TOKENS)
            lines.append(f"[{message.date[:10]}] {sender}: {text}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts) or None


@trace
async def process_request(
    request_text: str,
    file_text: str,
    context: Optional[RequestContext] = None,
    **tags,
) -> Tuple[FOIARequestData, str]:
    if tags:
        set_tags(**tags)

    if file_text:
        file_text = f"Attached Correspondence:\n{file_text}"
        request_text = f"{request_text}\n{file_text}"

    request_text = trim(request_text, 2000)

    extractedData = await b.ExtractRequestData(
        request_text,
        format_context(context),
    )
    status = map_status(extractedData)

    # if the first prompt marks it as payment, use the followup
    # payment validation prompt
    if status == MRStatus.PAYMENT:
        paymentData = await b.PaymentValidation(
            request_text,
        )
        # payment is not required before fufilling the request or
        # a response from the user is needed before the payment is made or
        # it is a request for a previous payment
        # mark as fix required
        if (
            not paymentData.required
            or paymentData.responseRequired
            or paymentData.notReceived
        ):
            status = MRStatus.FIX

    set_tags(
        status=status.value,
        has_tracking=str(extractedData.trackingNumber is not None),
        has_date=str(extractedData.dateEstimate is not None),
    )

    return (extractedData, status.value)
