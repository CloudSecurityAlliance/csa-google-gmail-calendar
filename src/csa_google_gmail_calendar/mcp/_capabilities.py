"""Which capability each MCP tool can require - so the server stops advertising authority its
tool surface cannot exercise.

The bug this fixes, found in the sibling project (`csa-google-workspace`) by a model that read
`describe_configuration`, planned work on the strength of it, and only then discovered the
tools did not exist: a hand-written policy can enable a capability no registered tool ever
uses, or - the direction that bites harder - can be missing a tool that a capability was meant
to reach. `policy._GATES` answers "what does this *Backend method* cost?". This answers "what
can this *server* actually reach?". Both are needed, because the MCP layer deliberately exposes
only part of the library (task 11/12 register a curated subset of `Backend`'s methods, not
every one of them, and `flavour` narrows the registered set further still).

**Fail closed both ways.** `tests/test_mcp_capabilities.py` asserts:
  1. every tool `create_server` registers appears as a key here (a tool that arrives
     undeclared would silently widen what the server claims), and
  2. every key here corresponds to a tool that is actually registered (a declaration with no
     tool is the csa-google-workspace bug above: it tells a model a capability is reachable
     when it is not).

A tool added in a later task and left out of this map is therefore caught immediately by
direction 1, in CI, rather than discovered by a model mid-session.
"""
from __future__ import annotations

# Tool name -> the capability a call to it can require, or None for a tool that needs none.
#
# `None` here means "does not gate on a capability at all" (auth-lifecycle tools, reachable
# regardless of which mail/calendar capabilities this deployment enables - see
# `_tools/auth.py`), which is a different statement from a *read* tool once mail/calendar tools
# exist: those still declare their own read capability (`MAIL_READ`/`CALENDAR_READ`), because
# `policy._GATES` gates every Backend method, reads included (see that module's fix-round-2
# note on why a read used to be `Gate(None)` and no longer is).
TOOL_CAPABILITIES: dict[str, str | None] = {
    # auth lifecycle: `authenticate`/`auth_status`/`logout` operate on the local token cache
    # (and, for `authenticate`, Google's OAuth endpoint) directly - never through
    # `PolicyBackend`/`Backend`, so no capability gates them. They are also the one part of
    # this server's surface that must stay reachable under `CSA_GGC_CAPABILITIES=none`: a
    # deployment with every mail/calendar capability disabled must still be able to log in.
    "authenticate": None,
    "auth_status": None,
    "logout": None,
    # --- Gmail reads (task 11, `_tools/mail_read.py`) - policy.MAIL_READ ---
    "search_messages": "mail.read",
    "get_message": "mail.read",
    "get_thread": "mail.read",
    "list_threads": "mail.read",
    "get_attachment": "mail.read",
    "list_labels": "mail.read",
    "list_drafts": "mail.read",
    "get_draft": "mail.read",
    # `list_history`/`get_profile` (task 13, deferred from task 3's `Backend.list_history`
    # landing with no tool over it yet). `whoami` calls the same Backend method as
    # `get_profile` (there is no separate "whoami" method on `Backend` - it is a narrower VIEW
    # of the identical call, not a new capability), so it is gated identically.
    "list_history": "mail.read",
    "get_profile": "mail.read",
    "whoami": "mail.read",
    # --- Gmail organising/composing (task 11, `_tools/mail_write.py`) - policy.MAIL_WRITE ---
    "create_draft": "mail.write",
    "draft_reply": "mail.write",
    "update_draft": "mail.write",
    "delete_draft": "mail.write",  # irreversible, but MAIL_WRITE per policy._GATES's own note
    "modify_message_labels": "mail.write",
    "modify_thread_labels": "mail.write",
    "archive_email": "mail.write",
    "archive_thread": "mail.write",
    "mark_read": "mail.write",
    "mark_unread": "mail.write",
    "create_label": "mail.write",
    "trash_email": "mail.write",
    "trash_thread": "mail.write",
    "untrash_email": "mail.write",
    "untrash_thread": "mail.write",
    "mark_spam": "mail.write",
    "unmark_spam": "mail.write",
    # --- Gmail sending (task 11, `_tools/mail_send.py`) - policy.MAIL_SEND ---
    "send_message": "mail.send",
    "send_draft": "mail.send",
    "reply": "mail.send",
    "reply_all": "mail.send",
    "forward": "mail.send",
    # --- Calendar reads (task 12, `_tools/calendar_read.py`) - policy.CALENDAR_READ ---
    "list_calendars": "calendar.read",
    "list_events": "calendar.read",
    "get_event": "calendar.read",
    "find_free_time": "calendar.read",  # calls Backend.query_freebusy, gated CALENDAR_READ
    # --- Calendar writes (task 12, `_tools/calendar_write.py`) - policy.CALENDAR_WRITE ---
    "create_event": "calendar.write",
    # tool name differs from the Backend method it calls (like archive_email->archive_message
    # above): "reschedule_event", not "update_event" - fix round 1 (CINO 2026-09-26), ADR-001:
    # a tool name is a claim made to a reader who cannot check it, and this tool moves an
    # event's time only, nothing else about it.
    "reschedule_event": "calendar.write",
    "respond_to_event": "calendar.write",
    "set_event_reminders": "calendar.write",
    "set_event_availability": "calendar.write",
    # --- Calendar delete (task 12, `_tools/calendar_write.py`) - policy.CALENDAR_DELETE,
    # OFF by default (see policy.DEFAULT_ENABLED) ---
    "delete_event": "calendar.delete",
    # --- The configuration surface (task 13, `_tools/config.py`/`demo.py`/`feedback.py`) ---
    # `None`, same reasoning as the auth-lifecycle tools above: none of these three touches
    # `Backend`/`PolicyBackend` at all (`describe_configuration` and `demonstration_plan` read
    # only this process's own `Policy`/tool registry; `report_a_problem` assembles a report from
    # local state). They are also, like the auth tools, reachable regardless of
    # `policy.enabled` and regardless of the active flavour (`_flavours.ALWAYS_REGISTERED`) - an
    # operator narrowing every mail/calendar capability away must still be able to see what is
    # configured, run the demo, and file a problem report.
    "describe_configuration": None,
    "demonstration_plan": None,
    "report_a_problem": None,
}


#: Tools that read before they write, and what that read needs. Without it they could only ever
#: refuse, so they are not offered: a listed tool is a promise that it can work.
ALSO_NEEDS: dict[str, str] = {
    **dict.fromkeys(("reply", "reply_all", "forward", "draft_reply"), "mail.read"),
    **dict.fromkeys(("reschedule_event", "set_event_reminders", "set_event_availability"),
                    "calendar.read"),
}


def enabled_tools(enabled: frozenset[str]) -> frozenset[str]:
    """Every tool that can do its whole job with these capabilities."""
    return frozenset(
        name for name, capability in TOOL_CAPABILITIES.items()
        if {capability, ALSO_NEEDS.get(name)} - {None} <= enabled)


def reachable_capabilities() -> frozenset[str]:
    """Capabilities some tool in this server can actually require."""
    return frozenset(c for c in TOOL_CAPABILITIES.values() if c is not None)
