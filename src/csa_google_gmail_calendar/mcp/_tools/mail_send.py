"""The Gmail sending tier (spec §5): `send_message`, `send_draft`, `reply`, `reply_all`,
`forward` - 5 tools, all gated `policy.MAIL_SEND`, all irreversible (mail put on the wire
cannot be recalled).

**Why `reply_all` is its own tool, not a `reply_all=True` argument on `reply`.** Getting the
recipient set wrong here is a public incident, not a bug report - the model choosing the wrong
BOOLEAN on a shared tool is a smaller, easier mistake than the model choosing the wrong TOOL
NAME, and the two tools' descriptions can each say exactly one thing rather than one
description branching on an argument (ADR-016's `respond_to_event` reasoning, applied to the
opposite conclusion for the opposite reason: there, one enum was clearer than three tools;
here, two tool NAMES are clearer than one boolean).

`reply`/`reply_all`/`forward` all read the ORIGINAL message via `backend.get_message` (never
`Mail.read_message` for header-only needs - that class exists to parse a body/attachments/
disclosure, which none of these three tools need for the original's HEADERS) to thread
`In-Reply-To`/`References` from its `Message-ID` and to compute recipients. `forward` is the
one exception: it also renders the original BODY (via `Mail`) to quote it, which is exactly
what that class is for.
"""
from __future__ import annotations

from dataclasses import dataclass

from mcp.server import MCPServer

from ... import _mime
from ... import policy as policy_mod
from ..._attachments import AttachmentPolicy
from ...backend import Backend
from ...exceptions import PolicyError
from ...mail import Mail
from ...sender import addresses
from ._base import WRITE, tool
from ._schemas import (
    Threading,
    ensure_fwd_prefix,
    ensure_re_prefix,
    header,
    threading_headers,
)


@dataclass(frozen=True)
class Reply:
    """Who a reply goes to, and what ties it to its conversation."""
    to: list[str]
    cc: list[str] | None
    subject: str
    thread_id: str
    threading: Threading


def _mailbox(address: str) -> str:
    """The mailbox an address reaches: `me+forms@x` is `me@x`. Only for recognising ourselves."""
    name, at, domain = address.strip().lower().rpartition("@")
    return name.partition("+")[0] + at + domain


def compose_reply(backend: Backend, message_id: str, *, everyone: bool) -> Reply:
    """Work out a reply to `message_id`, to its sender or to everyone on it except this
    account. One function for `reply`, `reply_all` and `draft_reply`, so a reply that was
    reviewed as a draft goes to the same people as one sent directly."""
    message = backend.get_message(message_id=message_id, fmt="metadata")
    headers = (message.get("payload") or {}).get("headers") or []
    # `Reply-To` is where the sender asked for answers: a help desk's case address, say.
    answer_to = [a for _, a in addresses([header(headers, "Reply-To")])]
    author = [a for _, a in addresses([header(headers, "From")])][:1]
    sender = answer_to or author
    # Only Gmail sets SENT, so it means this account wrote it, whatever From says.
    ours = "SENT" in (message.get("labelIds") or [])
    me = _mailbox(backend.get_profile().get("emailAddress") or "") if ours or everyone else ""
    mine = {me, *map(_mailbox, author)} if ours else {me}
    if ours:
        # An answer goes on to the people it was sent to, as in Gmail. But a web form sends as the
        # account, to the account, with the customer in Reply-To: then the customer is the one.
        sent_to = [a for _, a in addresses([header(headers, "To")])]
        customer = [a for a in answer_to if _mailbox(a) not in mine]
        only_me = bool(sent_to) and all(_mailbox(a) in mine for a in sent_to)
        sender = customer if only_me and customer else sent_to
    cc: list[str] = []
    if everyone:
        seen: set[str] = set()

        def new(addresses: list[str]) -> list[str]:
            found = []
            for address in addresses:
                key = address.strip().lower()
                if key and key not in seen and _mailbox(address) not in mine:
                    seen.add(key)
                    found.append(address)
            return found

        def named(name: str) -> list[str]:
            return [a for _, a in addresses([header(headers, name)])]

        to = [*new(sender), *new(named("To"))]
        cc = new(named("Cc"))
        if not to:
            to, cc = cc, []         # only the people copied are left
        if not to:
            raise PolicyError(
                "reply_all has nobody left to send to once your own address "
                f"({me or 'unknown'}) is excluded from the original message's "
                "From/To/Cc - it would otherwise send a reply to nobody but yourself")
    elif sender:
        to = sender
    elif ours:
        copied = addresses([header(headers, "Cc")])
        raise PolicyError(f"message {message_id!r} is one you sent, with nobody in To to reply to. "
                          f"Use {'reply_all for the people copied, or ' if copied else ''}send_message")
    else:
        raise PolicyError(f"message {message_id!r} has no readable From or Reply-To address to reply to")
    return Reply(to=to, cc=cc or None, subject=ensure_re_prefix(header(headers, "Subject")),
                 thread_id=message.get("threadId", message_id),
                 threading=threading_headers(headers))


def register_mail_send_tools(app: MCPServer, backend: Backend, policy_obj: policy_mod.Policy,
                             attach_policy: AttachmentPolicy | None = None) -> None:
    if policy_obj.allows("send_message"):
        @tool(app, annotations=WRITE)
        def send_message(to: list[str], subject: str, body: str,
                         cc: list[str] | None = None, bcc: list[str] | None = None,
                         attachments: list[str] | None = None,
                         html_body: str | None = None) -> dict[str, object]:
            """Send a brand-new message immediately - irreversible, with no undo. Prefer
            `create_draft` first when you are not certain of the content or recipients; a
            draft can be reviewed and edited, this cannot be recalled once sent.

            `attachments` are local file paths under the directory configured by
            `CSA_GGC_ATTACH_DIR` (refused, naming that variable, if unset); refused before
            reading their content if they would push the message over Gmail's 25 MB limit.
            This is REPLYING to nothing and starts a new thread - use `reply`/`reply_all` to
            respond within an existing conversation instead."""
            raw = _mime.build(to, subject, body, cc=cc, bcc=bcc, attachments=attachments,
                              attach_policy=attach_policy, html_body=html_body)
            return backend.send_message(raw=raw)

    if policy_obj.allows("send_draft"):
        @tool(app, annotations=WRITE)
        def send_draft(draft_id: str) -> dict[str, object]:
            """Send an existing draft as-is - irreversible. Use `get_draft` first to confirm
            its content, or `update_draft` to change it before sending."""
            return backend.send_draft(draft_id=draft_id)

    if policy_obj.allows("reply_message"):
        @tool(app, annotations=WRITE)
        def reply(message_id: str, body: str,
                 attachments: list[str] | None = None) -> dict[str, object]:
            """Reply to the sender of a message you received, or to everybody in To of one you sent.

            For a message you RECEIVED: the ORIGINAL SENDER ONLY, at their `Reply-To` address or
            addresses when the message gives one (`get_message` shows it, and it can differ from
            From: check it on an unexpected message) - never the other recipients.

            For a message YOU SENT: everybody in its To, as in Gmail; `reply_all` adds Cc, and
            people in Bcc are never included. To write to only one of several, use
            `send_message`. If its To was only you, with somebody else in `Reply-To`, as web forms
            do, the reply goes to them, whoever was in Cc or Bcc. If its To had anybody else, or an
            alias of yours it was not sent from, its `Reply-To` is not used: to answer that
            address, use `send_message`.

            If you mean to keep everyone who was on the original (its To and Cc, minus
            yourself) on the reply, use `reply_all` instead; choosing the wrong one of these
            two tools is exactly the mistake that makes a private reply public or drops people
            who expected to stay in the loop.

            Threads correctly: the subject gets exactly one `Re:` prefix (never doubled if the
            original already had one), and `In-Reply-To`/`References` are set from the
            original's `Message-ID` so mail clients (including Gmail's own) group this with the
            conversation instead of starting a new one. Sent within the same thread as the
            original - irreversible once sent. To let the person check it first, use
            `draft_reply`."""
            r = compose_reply(backend, message_id, everyone=False)
            raw = _mime.build(r.to, r.subject, body, attachments=attachments,
                              attach_policy=attach_policy, **r.threading)
            return backend.reply_message(raw=raw, thread_id=r.thread_id)

    if policy_obj.allows("reply_all_message"):
        @tool(app, annotations=WRITE)
        def reply_all(message_id: str, body: str,
                     attachments: list[str] | None = None) -> dict[str, object]:
            """Reply to the original sender AND every other original recipient - the set is
            exactly `{Reply-To, or else From} ∪ {To} ∪ {Cc}`, minus your OWN main address (read
            from `get_profile`), deduplicated case-insensitively. For a message YOU sent, that is
            its To and Cc, never its Bcc; if its To was only you, its `Reply-To`
            address and Cc. An alias of yours is not
            recognised, so a message sent to one gets you a copy of your own reply.

            Use `reply` to leave out the people in Cc and, on a message you received, the others in
            To - reply_all
            is the tool for keeping a group conversation intact, and using it when a private
            reply was intended is a real, public mistake, not merely an inconvenience to the
            wrong people.

            Threading is identical to `reply` (one `Re:` prefix, `In-Reply-To`/`References`
            from the original `Message-ID`). Irreversible once sent; `draft_reply` with
            `reply_to_everyone=true` makes the same reply as a draft to check first."""
            r = compose_reply(backend, message_id, everyone=True)
            raw = _mime.build(r.to, r.subject, body, cc=r.cc, attachments=attachments,
                              attach_policy=attach_policy, **r.threading)
            return backend.reply_all_message(raw=raw, thread_id=r.thread_id)

    if policy_obj.allows("forward_message"):
        @tool(app, annotations=WRITE)
        def forward(message_id: str, to: list[str], body: str | None = None,
                   cc: list[str] | None = None, bcc: list[str] | None = None,
                   attachments: list[str] | None = None) -> dict[str, object]:
            """Forward a message to NEW recipients, quoting the original sender, date, subject
            and body beneath your own optional `body` text. Unlike `reply`/`reply_all`, `to`
            is required here - forwarding has no "obvious" recipient to default to.

            The quoted content comes from the same parsing `get_message` uses (so it is
            already-converted Markdown, not raw HTML), and is untrusted - it was written by
            whoever sent the original message, not by you or the recipients of this forward.
            This does NOT carry the original's attachments forward automatically; pass their
            local paths again via `attachments` if you want them included in the new message
            (this server has no attachment-forwarding shortcut - see `get_attachment` to
            retrieve one first if you do not already have it on disk)."""
            parsed = Mail(backend).read_message(message_id)
            quoted = (
                "---------- Forwarded message ---------\n"
                f"From: {parsed.sender}\nDate: {parsed.date}\n"
                f"Subject: {parsed.subject}\nTo: {parsed.to}\n\n{parsed.body_markdown}"
            )
            full_body = f"{body}\n\n{quoted}" if body else quoted
            subject = ensure_fwd_prefix(parsed.subject)
            raw = _mime.build(to, subject, full_body, cc=cc, bcc=bcc, attachments=attachments,
                              attach_policy=attach_policy)
            return backend.forward_message(raw=raw)
