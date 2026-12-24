"""Structured-output shapes for the Gmail tools (`mail_read.py`/`mail_write.py`/
`mail_send.py`), and the small header/body helpers those tool modules share.

Plain `TypedDict`s built by hand, the same reasoning as
`../csa-google-workspace/src/csa_google_workspace/mcp/_schemas.py`: the wire shape is a
contract this project controls independently of `Backend`'s or `ParsedMessage`'s own internal
shape, and building it explicitly is what lets a field be renamed, added, or (as with
`transformations`, below) deliberately carried through without depending on either of those
internals staying byte-for-byte compatible with what a model reads.

**`transformations` is disclosure, not an implementation detail (DEC-021).** `ParsedMessage`
already computes it - every change `mail.py` made getting from a Gmail MIME tree to
`body_markdown` (HTML converted, hidden elements surfaced, codepoints stripped, bytes
replaced, the MIME tree truncated past `_MAX_MIME_DEPTH`). The one failure mode this module
exists to prevent is `message_out` building a response dict field-by-field and quietly leaving
that list out - so every call site is a single function, and this is the one place a future
field on `MessageOut` gets added or dropped, not four call sites each doing it slightly
differently.

**Body truncation, and why it defaults on.** A Gmail body can run to megabytes once HTML is
converted to Markdown (a long thread quoted inline, a newsletter's full boilerplate). Handing
the whole thing to a model by default spends its context on content nobody asked to read in
full - and unlike `search_messages`/`list_threads` truncation (which is Gmail's own pagination,
disclosed via `next_page_token`), a silently truncated BODY is the exact failure this plan has
hit before: the model sees a partial answer and has no signal it is one. `message_out` never
drops characters without saying so - `body_truncated` is `True` whenever the returned
`body_markdown` is shorter than the parsed body, and the tool's own docstring tells a caller
how to opt out (`full_body=True`).
"""
from __future__ import annotations

import base64
from dataclasses import asdict

# `pragma: no cover` on the `if`, which excludes BOTH arms - and that is the point. A one-arm
# pragma is only ever right on half the matrix: the `else` was excluded for >=3.12, so 3.10 and
# 3.11 then reported the `if` arm uncovered instead. Whichever interpreter runs, exactly one arm
# executes and the other is structurally unreachable on it; no monkeypatch of `sys.version_info`
# re-runs a module-level import that already ran. Excluding the version fork entirely is the
# honest statement: this is a compatibility shim, not logic, and neither arm is ever "missing
# a test".
from typing import (
    Any,
    NotRequired,
    TypedDict,  # pragma: no cover
    cast,
)

from ...backend import Backend
from ...exceptions import NotFoundError
from ...mail import AttachmentRef, Mail, ParsedMessage

#: Chosen generously (roughly 800-1000 English words of Markdown) so an ordinary message needs
#: no `full_body=True` follow-up call at all - this bounds the OUTLIER (a multi-megabyte body
#: after HTML->Markdown conversion), not the common case. Not tied to any Gmail limit; purely
#: this server's own context-cost judgement call.
BODY_PREVIEW_CHARS = 4000


def header(headers: list[dict[str, Any]] | None, name: str) -> str:
    """Case-insensitive header lookup over a Gmail message resource's `payload.headers` list -
    the same shape `mail.py`'s own private `_header` reads, duplicated here (rather than
    imported) because that one is `mail.py`'s internal MIME-walking concern and this is a
    much shallower one: `reply`/`reply_all`/`forward` only ever need a handful of header
    VALUES off an already-fetched message, never the body/attachment walk `mail.py` owns.
    """
    for h in headers or ():
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def ensure_re_prefix(subject: str) -> str:
    """`Re: <subject>`, without doubling a prefix that is already there. Gmail's own web client
    treats `Re:`/`RE:`/`re:` interchangeably; matched case-insensitively here for the same
    reason - a client that already sent `RE: budget` should not come back as `Re: RE: budget`.
    """
    subject = subject or "(no subject)"
    if subject.strip().lower().startswith("re:"):
        return subject
    return f"Re: {subject}"


def ensure_fwd_prefix(subject: str) -> str:
    subject = subject or "(no subject)"
    if subject.strip().lower().startswith("fwd:") or subject.strip().lower().startswith("fw:"):
        return subject
    return f"Fwd: {subject}"


class Threading(TypedDict, total=False):
    """The two headers that tie a message to the one it answers, as `_mime.build` takes them."""
    in_reply_to: str | None
    references: str | None


def threading_headers(headers: list[dict[str, Any]] | None) -> Threading:
    """`In-Reply-To` and `References` for a reply to the message these headers are from.

    `References` carries the whole chain, not only the message answered (RFC 5322 3.6.4):
    without it, a mail program that is missing one message splits the conversation. Runs of
    whitespace become one space, because a long chain can arrive folded over several lines.
    """
    parent = " ".join(header(headers, "Message-ID").split())
    chain = " ".join(header(headers, "References").split())
    return {"in_reply_to": parent or None, "references": f"{chain} {parent}".strip() or None}


def clip(body: str, *, full_body: bool) -> tuple[str, bool]:
    """The body, or the start of it, and whether anything was left out."""
    if full_body or len(body) <= BODY_PREVIEW_CHARS:
        return body, False
    return body[:BODY_PREVIEW_CHARS], True


class AttachmentRefOut(TypedDict):
    attachment_id: str
    filename: str
    mime_type: str
    size_bytes: int


def attachment_ref_out(a: AttachmentRef) -> AttachmentRefOut:
    return {"attachment_id": a.attachment_id, "filename": a.filename,
            "mime_type": a.mime_type, "size_bytes": a.size_bytes}


class CheckOut(TypedDict):
    result: str
    domain: str
    matches_from: bool
    detail: str


class SenderChecksOut(TypedDict):
    verdict: str
    reason: str
    spf: CheckOut | None
    dkim: list[CheckOut]
    dmarc: CheckOut | None
    arc: str | None
    source: str | None
    claimed_signers: list[str]
    warnings: list[str]


class HeaderOut(TypedDict):
    name: str
    value: str


class MessageOut(TypedDict):
    id: str
    thread_id: str
    subject: str
    sender: str
    to: str
    cc: str
    reply_to: str
    date: str
    body_markdown: str
    body_source: str
    body_truncated: bool
    attachments: list[AttachmentRefOut]
    label_ids: list[str]
    transformations: list[str]
    return_path: str
    sender_checks: SenderChecksOut
    headers: NotRequired[list[HeaderOut]]


def message_out(parsed: ParsedMessage, *, full_body: bool,
                include_headers: bool = False) -> MessageOut:
    body, truncated = clip(parsed.body_markdown, full_body=full_body)
    out: MessageOut = {
        "id": parsed.id, "thread_id": parsed.thread_id, "subject": parsed.subject,
        "sender": parsed.sender, "to": parsed.to, "cc": parsed.cc,
        "reply_to": parsed.reply_to, "date": parsed.date,
        "body_markdown": body, "body_source": parsed.body_source,
        "body_truncated": truncated,
        "attachments": [attachment_ref_out(a) for a in parsed.attachments],
        "label_ids": list(parsed.label_ids),
        "transformations": list(parsed.transformations),
        "return_path": parsed.return_path,
        # A plain dict, not the dataclass: `_untrusted.scrub` reads dicts, and these values come
        # from whoever sent the message.
        "sender_checks": cast(SenderChecksOut, asdict(parsed.sender_checks)),
    }
    if include_headers:
        out["headers"] = [{"name": h.get("name", ""), "value": h.get("value", "")}
                          for h in parsed.headers]
    return out


class MessageSummaryOut(TypedDict):
    id: str
    thread_id: str
    # Only with `include_headers`. Null when the message went away between the two reads.
    date: NotRequired[str | None]
    sender: NotRequired[str | None]
    to: NotRequired[str | None]
    cc: NotRequired[str | None]
    subject: NotRequired[str | None]


class SearchMessagesOut(TypedDict):
    messages: list[MessageSummaryOut]
    result_size_estimate: int
    next_page_token: str | None
    truncated: bool


def search_messages_out(raw: dict[str, Any]) -> SearchMessagesOut:
    token = raw.get("nextPageToken")
    return {
        "messages": [{"id": m["id"], "thread_id": m.get("threadId", m["id"])}
                     for m in raw.get("messages", [])],
        "result_size_estimate": raw.get("resultSizeEstimate", 0),
        "next_page_token": token,
        # An explicit boolean, not left for the model to infer from `next_page_token`'s mere
        # presence - "25 of 300" must not read as "here are the 25 results" (see this task's
        # brief on pagination surfaced to the model).
        "truncated": token is not None,
    }


def add_headers(out: SearchMessagesOut, backend: Backend) -> SearchMessagesOut:
    """Fill in each row's headers, one small read per message. No body or snippet is copied."""
    for row in out["messages"]:
        try:
            message = backend.get_message(message_id=row["id"], fmt="metadata")
        except NotFoundError:
            row.update({"date": None, "sender": None, "to": None, "cc": None, "subject": None})
            continue
        headers = (message.get("payload") or {}).get("headers")
        row.update({"date": header(headers, "Date"), "sender": header(headers, "From"),
                    "to": header(headers, "To"), "cc": header(headers, "Cc"),
                    "subject": header(headers, "Subject")})
    return out


class ThreadSummaryOut(TypedDict):
    id: str
    snippet: str


class ListThreadsOut(TypedDict):
    threads: list[ThreadSummaryOut]
    result_size_estimate: int
    next_page_token: str | None
    truncated: bool


def list_threads_out(raw: dict[str, Any]) -> ListThreadsOut:
    token = raw.get("nextPageToken")
    return {
        "threads": [{"id": t["id"], "snippet": t.get("snippet", "")}
                    for t in raw.get("threads", [])],
        "result_size_estimate": raw.get("resultSizeEstimate", 0),
        "next_page_token": token,
        "truncated": token is not None,
    }


class ThreadMessageSummaryOut(TypedDict):
    id: str
    sender: str
    subject: str
    date: str
    snippet: str
    label_ids: list[str]


class ThreadOut(TypedDict):
    id: str
    messages: list[ThreadMessageSummaryOut]


def thread_out(raw: dict[str, Any]) -> ThreadOut:
    """Message SUMMARIES, deliberately never full bodies - see the module docstring on body
    size. A caller that needs one message's full content calls `get_message` with its id."""
    out_messages: list[ThreadMessageSummaryOut] = []
    for m in raw.get("messages", []):
        headers = (m.get("payload") or {}).get("headers") or []
        out_messages.append({
            "id": m.get("id", ""),
            "sender": header(headers, "From"),
            "subject": header(headers, "Subject"),
            "date": header(headers, "Date"),
            "snippet": m.get("snippet", ""),
            "label_ids": list(m.get("labelIds") or []),
        })
    return {"id": raw.get("id", ""), "messages": out_messages}


def _decode_b64(data: str) -> bytes:
    """Gmail-style base64url, padding stripped by the API and restored here - the same
    recipe `mail.py._decode` uses for body parts, applied to raw bytes rather than decoded
    text (an attachment's bytes are not necessarily UTF-8 text at all)."""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded)


def decode_attachment_bytes(data: str) -> bytes:
    return _decode_b64(data)


class DraftOut(TypedDict):
    id: str
    message_id: str
    thread_id: str
    subject: str
    to: str
    cc: str
    bcc: str
    body_preview: str
    body_truncated: bool
    attachments: list[AttachmentRefOut]
    transformations: list[str]
    preview_available: bool


def draft_out(draft: dict[str, Any], *, full_body: bool) -> DraftOut:
    """A draft in full. Google returns a draft as an ordinary message with a parsed `payload`;
    there is no `raw` in it unless asked for, which is why reading `raw` here showed every
    real draft as blank (#49)."""
    message = draft.get("message") or {}
    parsed = Mail.parse(message)
    body, truncated = clip(parsed.body_markdown, full_body=full_body)
    return {
        "id": draft.get("id", ""), "message_id": parsed.id, "thread_id": parsed.thread_id,
        "subject": parsed.subject, "to": parsed.to, "cc": parsed.cc, "bcc": parsed.bcc,
        "body_preview": body, "body_truncated": truncated,
        "attachments": [attachment_ref_out(a) for a in parsed.attachments],
        "transformations": list(parsed.transformations),
        "preview_available": "payload" in message,
    }


class DraftSummaryOut(TypedDict):
    id: str
    message_id: str
    thread_id: str
    subject: str
    to: str
    cc: str
    snippet: str
    preview_available: bool


class ListDraftsOut(TypedDict):
    drafts: list[DraftSummaryOut]
    result_size_estimate: int
    next_page_token: str | None
    truncated: bool


def list_drafts_out(raw: dict[str, Any], backend: Backend) -> ListDraftsOut:
    """Google lists drafts as bare ids, so each one takes a small read of its headers. By draft
    id, because the message id changes whenever the draft is saved."""
    token = raw.get("nextPageToken")
    rows: list[DraftSummaryOut] = []
    for draft in raw.get("drafts", []):
        reference = draft.get("message") or {}
        try:
            message = backend.get_draft(draft_id=draft["id"], fmt="metadata").get("message") or {}
        except NotFoundError:           # sent or deleted since the list was made
            message = {}
        headers = (message.get("payload") or {}).get("headers")
        rows.append({
            "id": draft["id"], "message_id": message.get("id", reference.get("id", "")),
            "thread_id": message.get("threadId", reference.get("threadId", "")),
            "subject": header(headers, "Subject"), "to": header(headers, "To"),
            "cc": header(headers, "Cc"), "snippet": message.get("snippet", ""),
            "preview_available": bool(message),
        })
    return {"drafts": rows, "result_size_estimate": raw.get("resultSizeEstimate", 0),
            "next_page_token": token, "truncated": token is not None}


class GetAttachmentOut(TypedDict):
    path: str
    filename: str
    size_bytes: int


class ProfileOut(TypedDict):
    email_address: str
    messages_total: int
    threads_total: int
    history_id: str


def profile_out(raw: dict[str, Any]) -> ProfileOut:
    """Gmail's own `users.getProfile` shape, renamed to this project's snake_case convention -
    same reasoning as every other `*_out` builder in this module: the wire shape is a contract
    this project controls, not a re-export of whatever key spelling the upstream API happens
    to use."""
    return {
        "email_address": raw.get("emailAddress", ""),
        "messages_total": raw.get("messagesTotal", 0),
        "threads_total": raw.get("threadsTotal", 0),
        "history_id": raw.get("historyId", ""),
    }


class WhoamiOut(TypedDict):
    email_address: str


def whoami_out(raw: dict[str, Any]) -> WhoamiOut:
    """The one field `whoami` exists to answer - see that tool's own docstring in
    `mail_read.py` for why it is a separate, narrower tool rather than telling every caller to
    read `get_profile()["email_address"]` themselves."""
    return {"email_address": raw.get("emailAddress", "")}


class HistoryOut(TypedDict):
    history: list[dict[str, Any]]
    history_id: str
    next_page_token: str | None
    truncated: bool


def history_out(raw: dict[str, Any], *, start_history_id: str) -> HistoryOut:
    """Passed through mostly unchanged, the same choice `_list_events_out` (`calendar_read.py`)
    makes for `events`: a `History` record's own internal shape (`messagesAdded`,
    `labelsRemoved`, and so on, each nesting a partial message resource) is Gmail's, not this
    project's, to redesign, and duplicating that whole nested schema by hand buys nothing a
    passthrough does not already give a caller who reads Gmail's own `history.list`
    documentation. Only the two keys this project renames (`historyId` -> `history_id`) and a
    `start_history_id` used only as this function's own fallback (never as a business value the
    caller should read as their answer) are new.

    While there are more pages, `history_id` stays at the starting point. Google sends the
    newest id with every page; passing that on made a caller who saved it skip the rest (#63)."""
    token = raw.get("nextPageToken")
    return {
        "history": raw.get("history", []),
        "history_id": start_history_id if token else raw.get("historyId", start_history_id),
        "next_page_token": token,
        "truncated": token is not None,
    }
