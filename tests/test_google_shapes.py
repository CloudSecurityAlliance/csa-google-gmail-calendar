"""Tools called the way a client calls them, over answers in the shape Google documents.

`_call` goes through the tool's own input and output schemas, so a result that does not match
what the tool declares fails here instead of in somebody's session (#20). `_api` is the real
`ApiBackend` over canned Google answers: `FakeBackend` once kept a draft's `raw`, which Google
never returns, and every test passed while every real draft showed as blank (#49).
"""
import base64
import email
import email.policy
import http.client
import json
import os
import socket
import threading

import anyio
import httplib2
import pytest
from google.auth import exceptions as google_auth_exc
from googleapiclient.errors import HttpError
from mcp.server.mcpserver.exceptions import ToolError

from csa_google_gmail_calendar import auth, policy
from csa_google_gmail_calendar._transport import SendOnceHttp, _Once
from csa_google_gmail_calendar.backend import (
    HISTORY_PAGE,
    ApiBackend,
    FakeBackend,
    _map_http_error,
    _payload_of,
)
from csa_google_gmail_calendar.exceptions import (
    AccessError,
    ApiError,
    AuthError,
    NotFoundError,
    OutcomeUnknownError,
)
from csa_google_gmail_calendar.mcp import cli, create_server
from csa_google_gmail_calendar.mcp._tools._base import CURRENT_CALL
from csa_google_gmail_calendar.policy import PolicyBackend


@pytest.fixture(autouse=True)
def _outside_any_tool_call():
    """A tool called directly by another test leaves its marker in this thread."""
    CURRENT_CALL.set(None)


def _call(backend, name, enabled=policy.DEFAULT_ENABLED, **arguments):
    p = policy.Policy(frozenset(enabled))
    server = create_server(PolicyBackend(backend, p), p)

    async def run():
        return await server.call_tool(name, arguments)
    result = anyio.run(run)
    assert result.structured_content is not None
    return result.structured_content


class _Request:
    def __init__(self, method, answer):
        self.method, self._answer = method, answer
        self.headers = {}

    def execute(self):
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


class _Google:
    """Answers each `resource.method` from `answers`: a value, an exception to raise, or a
    function of the call's arguments. Records every call. An unlisted call is an error."""

    def __init__(self, answers, calls, path=""):
        self._answers, self.calls, self._path = answers, calls, path

    def __getattr__(self, name):
        path = f"{self._path}.{name}".lstrip(".")

        def call(**kwargs):
            if path in self._answers:
                answer = self._answers[path]
                method = "GET" if name in ("list", "get", "getProfile") else "POST"
                request = _Request(method, answer(**kwargs) if callable(answer) else answer)
                self.calls.append((path, {**kwargs, "_headers": request.headers}))
                return request
            assert any(k.startswith(path + ".") for k in self._answers), f"unexpected call: {path}"
            return _Google(self._answers, self.calls, path)
        return call


def _api(answers):
    google = _Google(answers, [])
    return ApiBackend(google, google), google.calls


def _b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _headers(**named):
    return [{"name": k.replace("_", "-"), "value": v} for k, v in named.items()]


def _sent(fake_or_call):
    raw = fake_or_call["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)),
                                    policy=email.policy.default)


# --- drafts (#49, #48) ------------------------------------------------------------------------

DRAFT_MESSAGE = {
    "id": "m9", "threadId": "t1", "labelIds": ["DRAFT"], "snippet": "Hello",
    "payload": {
        "mimeType": "multipart/mixed", "filename": "", "body": {"size": 0},
        "headers": _headers(To="a@example.com", Bcc="b@example.com", Subject="Plan"),
        "parts": [
            {"mimeType": "text/plain", "filename": "", "headers": [],
             "body": {"size": 5, "data": _b64("Hello" * 1000)}},
            {"mimeType": "application/pdf", "filename": "plan.pdf", "headers": [],
             "body": {"size": 9, "attachmentId": "att1"}}]}}


def test_get_draft_reads_the_payload_google_returns():
    api, _ = _api({"users.drafts.get": {"id": "d1", "message": DRAFT_MESSAGE}})
    out = _call(api, "get_draft", draft_id="d1")
    assert (out["subject"], out["to"], out["bcc"]) == ("Plan", "a@example.com", "b@example.com")
    assert out["preview_available"] is True and out["body_truncated"] is True
    assert out["body_preview"].startswith("Hello")
    assert [a["filename"] for a in out["attachments"]] == ["plan.pdf"]
    full = _call(api, "get_draft", draft_id="d1", full_body=True)
    assert full["body_truncated"] is False
    assert len(full["body_preview"]) > len(out["body_preview"])


def test_a_draft_google_returned_without_content_says_so():
    api, _ = _api({"users.drafts.get": {"id": "d1", "message": {"id": "m9", "threadId": "t1"}}})
    assert _call(api, "get_draft", draft_id="d1")["preview_available"] is False


def test_list_drafts_fetches_the_headers_google_leaves_out():
    gone = _error(404, "Not Found")
    headers_only = {k: v for k, v in DRAFT_MESSAGE.items() if k != "payload"} | {
        "id": "m10", "payload": {"headers": DRAFT_MESSAGE["payload"]["headers"]}}
    api, calls = _api({
        "users.drafts.list": {"resultSizeEstimate": 2, "drafts": [
            {"id": "d1", "message": {"id": "m9", "threadId": "t1"}},
            {"id": "d2", "message": {"id": "m8", "threadId": "t2"}}]},
        "users.drafts.get": lambda id, **_: (
            {"id": "d1", "message": headers_only} if id == "d1" else gone)})
    first, second = _call(api, "list_drafts")["drafts"]
    assert (first["subject"], first["to"], first["snippet"]) == ("Plan", "a@example.com", "Hello")
    # Saved again since the list was made: a new message id, the same draft.
    assert first["preview_available"] is True and first["message_id"] == "m10"
    assert (second["id"], second["preview_available"]) == ("d2", False)
    assert all(kw["format"] == "metadata" for path, kw in calls if path == "users.drafts.get")


def _mailbox(**extra):
    return FakeBackend(threads={"t1": {}}, messages={"m1": {
        "id": "m1", "threadId": "t1", "payload": {"mimeType": "text/plain", "headers": _headers(
            From="Sam <sam@example.org>", To="me@example.com, kim@example.org",
            Cc="lee@example.org", Subject="Budget", Message_ID="<two@example.org>",
            References="<zero@example.org>\r\n <one@example.org>")}}}, **extra)


@pytest.mark.parametrize("everyone,to,cc", [
    (False, "sam@example.org", None),
    (True, "sam@example.org, kim@example.org", "lee@example.org"),
])
def test_draft_reply_is_the_reply_unsent(everyone, to, cc):
    fake = _mailbox()
    fake.profile = {"emailAddress": "me@example.com"}
    made = _call(fake, "draft_reply", message_id="m1", body="Fine by me",
                 reply_to_everyone=everyone)
    assert fake.sent == []
    assert made["message"]["threadId"] == "t1"
    written = _sent(fake.drafts[made["id"]]["message"])
    assert written["To"] == to and written["Cc"] == cc and written["Subject"] == "Re: Budget"
    assert written["In-Reply-To"] == "<two@example.org>"
    assert written["References"].split() == [
        "<zero@example.org>", "<one@example.org>", "<two@example.org>"]

    _call(fake, "reply_all" if everyone else "reply", message_id="m1", body="Fine by me")
    direct = _sent(fake.sent[-1])
    for name in ("To", "Cc", "Subject", "In-Reply-To", "References"):
        assert direct[name] == written[name], name


def test_the_text_of_an_attached_email_is_not_this_messages_text():
    inner = {"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "text/plain", "body": {"data": _b64("their words")}},
        {"mimeType": "text/csv", "filename": "in.csv", "body": {"attachmentId": "a2"}}]}
    message = {"id": "m1", "payload": {"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "text/html", "body": {"data": _b64("<p>my words</p>")}},
        {"mimeType": "Message/RFC822", "filename": "old.eml", "body": {"attachmentId": "a1"},
         "parts": [inner]}]}}
    api, _ = _api({"users.messages.get": message})
    out = _call(api, "get_message", message_id="m1")
    assert out["body_markdown"].strip() == "my words"
    assert [a["filename"] for a in out["attachments"]] == ["old.eml", "in.csv"]


@pytest.mark.parametrize("everyone,to", [
    (False, "case-42@support.example"),
    (True, "case-42@support.example, kim@example.org"),
])
def test_a_reply_goes_where_the_sender_asked(everyone, to):
    fake = _mailbox()
    fake.profile = {"emailAddress": "me@example.com"}
    fake.messages["m1"]["payload"]["headers"] += _headers(Reply_To="Desk <case-42@support.example>")
    made = _call(fake, "draft_reply", message_id="m1", body="x", reply_to_everyone=everyone)
    assert _sent(fake.drafts[made["id"]]["message"])["To"] == to
    assert _call(fake, "get_message", message_id="m1")["reply_to"].endswith(
        "<case-42@support.example>")


def test_reply_all_when_only_the_people_copied_are_left():
    fake = _mailbox()
    fake.profile = {"emailAddress": "me@example.com"}
    fake.messages["m1"]["payload"]["headers"] = _headers(
        From="me@example.com", To="me@example.com", Cc="lee@example.org", Subject="x")
    _call(fake, "reply_all", message_id="m1", body="x")
    assert _sent(fake.sent[-1])["To"] == "lee@example.org" and _sent(fake.sent[-1])["Cc"] is None


def test_editing_a_reply_draft_keeps_it_in_its_conversation():
    fake = _mailbox()
    made = _call(fake, "draft_reply", message_id="m1", body="One")
    edited = _call(fake, "update_draft", draft_id=made["id"], to=["sam@example.org"],
                   subject="Re: Budget", body="Two")
    assert edited["message"]["threadId"] == "t1"
    written = _sent(fake.drafts[made["id"]]["message"])
    assert written["In-Reply-To"] == "<two@example.org>"
    assert len(written["References"].split()) == 3
    _call(fake, "send_draft", draft_id=made["id"])
    assert fake.sent[-1]["threadId"] == "t1"


def test_editing_a_draft_without_mail_read_still_works():
    fake = FakeBackend()
    made = fake.create_draft(raw=_b64("Subject: x\r\n\r\nx"))
    out = _call(fake, "update_draft", enabled={"mail.write"}, draft_id=made["id"],
                to=["a@example.com"], subject="New", body="y")
    assert out["id"] == made["id"]


def test_editing_a_draft_that_is_gone_is_not_found():
    with pytest.raises(NotFoundError):
        FakeBackend().update_draft(draft_id="gone", raw="eA")


def test_the_thread_id_reaches_google_on_both_draft_calls():
    api, calls = _api({"users.drafts.create": {}, "users.drafts.update": {}})
    api.create_draft(raw="eA", thread_id="t1")
    api.update_draft(draft_id="d1", raw="eA", thread_id="t1")
    api.create_draft(raw="eA")
    assert [kw["body"]["message"] for _, kw in calls] == [
        {"raw": "eA", "threadId": "t1"}, {"raw": "eA", "threadId": "t1"}, {"raw": "eA"}]


def test_the_stand_in_stores_an_attachment_as_google_does():
    raw = _b64("Subject: x\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
               "--b\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
               "--b\r\nContent-Type: text/csv\r\nContent-Disposition: attachment; "
               "filename=a.csv\r\n\r\n1,2\r\n--b--\r\n")
    stored = {}
    text, attached = _payload_of(raw, stored)["parts"]
    assert "data" in text["body"] and "attachmentId" not in text["body"]
    assert attached["filename"] == "a.csv" and "data" not in attached["body"]
    assert base64.urlsafe_b64decode(
        stored[attached["body"]["attachmentId"]]["data"] + "==").strip() == b"1,2"


def test_a_part_that_cannot_be_read_is_said_to_exist():
    """Gmail may keep a named file inline, or a long text apart. Editing a draft without
    knowing would lose it."""
    message = {"id": "m1", "payload": {"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "text/plain", "body": {"attachmentId": "big", "size": 9}},
        {"mimeType": "application/pdf", "filename": "plan.pdf", "body": {"data": "eA"}}]}}
    api, _ = _api({"users.drafts.get": {"id": "d1", "message": message}})
    notes = " ".join(_call(api, "get_draft", draft_id="d1")["transformations"])
    assert "a text/plain part" in notes and "'plan.pdf'" in notes


# --- listing without reading (#56) --------------------------------------------------------------

def test_search_can_return_headers_and_never_the_body():
    api, calls = _api({
        "users.messages.list": {"messages": [{"id": "m9", "threadId": "t1"},
                                             {"id": "m8", "threadId": "t2"}]},
        "users.messages.get": lambda id, **_: DRAFT_MESSAGE if id == "m9" else _error(404, "x")})
    first, second = _call(api, "search_messages", query="x", include_headers=True)["messages"]
    assert (first["subject"], first["to"], first["sender"]) == ("Plan", "a@example.com", "")
    assert second["subject"] is None
    assert "Hello" not in json.dumps([first, second])
    assert calls[1][1]["format"] == "metadata"


def test_search_without_headers_makes_one_request():
    api, calls = _api({"users.messages.list": {"messages": [{"id": "m9", "threadId": "t1"}]}})
    assert _call(api, "search_messages", query="x")["messages"] == [
        {"id": "m9", "thread_id": "t1"}]
    assert len(calls) == 1


def test_search_with_headers_limits_the_number_of_requests():
    with pytest.raises(ToolError, match="at most 100"):
        _call(FakeBackend(), "search_messages", query="x", limit=101, include_headers=True)


# --- pages (#63) --------------------------------------------------------------------------------

def test_history_does_not_move_on_until_the_last_page():
    fake = FakeBackend(history=[{"id": str(n)} for n in range(11, 11 + HISTORY_PAGE + 5)])
    first = _call(fake, "list_history", start_history_id="10")
    assert first["truncated"] is True and first["history_id"] == "10"
    last = _call(fake, "list_history", start_history_id="10",
                 page_token=first["next_page_token"])
    assert last["truncated"] is False
    assert last["history_id"] == str(10 + HISTORY_PAGE + 5)
    assert len(first["history"]) + len(last["history"]) == HISTORY_PAGE + 5


def test_the_history_page_token_reaches_google():
    api, calls = _api({"users.history.list": {"historyId": "9"}})
    api.list_history(start_history_id="5", page_token="p2")
    assert calls[0][1]["pageToken"] == "p2" and calls[0][1]["startHistoryId"] == "5"


def test_every_page_of_calendars_is_read():
    pages = {None: {"items": [{"id": "a"}], "nextPageToken": "p2"}, "p2": {"items": [{"id": "b"}]}}
    api, _ = _api({"calendarList.list": lambda pageToken=None, **_: pages[pageToken]})
    assert [c["id"] for c in _call(api, "list_calendars")["calendars"]] == ["a", "b"]


def test_a_calendar_list_that_never_ends_is_an_error_not_a_partial_answer():
    api, calls = _api({"calendarList.list": {"items": [{"id": "a"}], "nextPageToken": "again"}})
    with pytest.raises(ApiError, match="too many to list"):
        api.list_calendars()
    assert len(calls) == 100


# --- repeating events, reminders, showing as free (#55, #35) ------------------------------------

DAY = {"time_min": "2026-12-22T00:00:00Z", "time_max": "2026-12-23T00:00:00Z"}


@pytest.mark.parametrize("arguments,expanded", [
    (DAY, True), ({}, False), ({"time_min": DAY["time_min"]}, False),
    ({**DAY, "expand_recurring": False}, False),
    ({"time_min": DAY["time_min"], "expand_recurring": True}, True),
])
def test_when_repeats_are_expanded(arguments, expanded):
    api, calls = _api({"events.list": {"items": []}})
    assert _call(api, "list_events", **arguments)["recurring_expanded"] is expanded
    sent = calls[0][1]
    assert (sent.get("singleEvents"), sent.get("orderBy")) == (
        (True, "startTime") if expanded else (None, None))


def test_expanding_without_a_bound_is_refused():
    with pytest.raises(ToolError, match="needs time_min or time_max"):
        _call(FakeBackend(), "list_events", expand_recurring=True)


def test_a_day_shows_the_repeat_on_that_day_not_the_start_of_the_series():
    def on(day, **extra):
        return {"id": f"s_{day}", "start": {"dateTime": f"{day}T09:00:00Z"},
                "end": {"dateTime": f"{day}T10:00:00Z"}, **extra}
    late = {**on("2026-12-22"), "id": "one-off", "start": {"dateTime": "2026-12-22T08:00:00Z"}}
    series = {**on("2024-01-02"), "id": "s", "recurrence": ["RRULE:FREQ=WEEKLY"], "_instances": [
        on("2026-12-15"), on("2026-12-22"),
        {**on("2026-12-22"), "id": "gone", "status": "cancelled"}]}
    fake = FakeBackend(events={"s": series, "one-off": late})
    assert [e["id"] for e in _call(fake, "list_events", **DAY)["events"]] == [
        "one-off", "s_2026-12-22"]


def _event_backend():
    return FakeBackend(events={"e1": {
        "id": "e1", "etag": '"1"', "summary": "Review", "start": {"dateTime": DAY["time_min"]},
        "end": {"dateTime": DAY["time_max"]}}})


@pytest.mark.parametrize("arguments,stored", [
    ({"reminders": [{"method": "email", "minutes": 10}]},
     {"useDefault": False, "overrides": [{"method": "email", "minutes": 10}]}),
    ({"reminders": []}, {"useDefault": False, "overrides": []}),
    ({}, {"useDefault": True}),
])
def test_set_event_reminders(arguments, stored):
    fake = _event_backend()
    _call(fake, "set_event_reminders", event_id="e1", **arguments)
    assert fake.events["e1"]["reminders"] == stored
    assert fake.events["e1"]["summary"] == "Review"


@pytest.mark.parametrize("reminders", [
    [{"method": "sms", "minutes": 1}], [{"method": "email", "minutes": 40321}],
    [{"method": "popup", "minutes": 1}] * 6])
def test_reminders_google_would_refuse_never_reach_it(reminders):
    with pytest.raises(ToolError, match="validation error"):
        _call(_event_backend(), "set_event_reminders", event_id="e1", reminders=reminders)


def test_the_event_tools_send_the_etag_and_notify_nobody():
    api, calls = _api({"events.get": {"id": "e1", "etag": '"1"'}, "events.patch": {"id": "e1"}})
    _call(api, "set_event_availability", event_id="e1", show_as="free")
    path, sent = calls[-1]
    assert path == "events.patch"
    assert sent["body"] == {"transparency": "transparent"} and sent["sendUpdates"] == "none"
    assert sent["_headers"] == {"If-Match": '"1"'}


@pytest.mark.parametrize("show_as,stored", [("free", "transparent"), ("busy", "opaque")])
def test_set_event_availability(show_as, stored):
    fake = _event_backend()
    _call(fake, "set_event_availability", event_id="e1", show_as=show_as)
    assert fake.events["e1"]["transparency"] == stored


def test_create_event_takes_reminders_and_free():
    fake = FakeBackend()
    made = _call(fake, "create_event", summary="Marker", start=DAY["time_min"],
                 end=DAY["time_max"], reminders=[], show_as="free")
    assert made["transparency"] == "transparent"
    assert made["reminders"] == {"useDefault": False, "overrides": []}


# --- what a failure says (#63) ------------------------------------------------------------------

def _error(status, message, reason=None):
    response = httplib2.Response({"status": str(status)})
    response.reason = message
    errors = [{"reason": reason}] if reason else []
    return HttpError(response, json.dumps(
        {"error": {"message": message, "errors": errors}}).encode())


class _DecodeRatioError(Exception):
    """As httplib2's own: no base class but Exception."""


_LOST = [_DecodeRatioError(), [], "<html>Gateway error</html>", _error(503, "Backend Error"), TimeoutError(),
         ConnectionResetError(),
         http.client.IncompleteRead(b""), httplib2.RedirectLimit("x", None, None),
         json.JSONDecodeError("x", "", 0)]


@pytest.mark.parametrize("failure", _LOST, ids=lambda f: type(f).__name__)
def test_a_send_that_failed_unclearly_is_never_called_safe_to_repeat(failure):
    api, _ = _api({"users.messages.send": failure})
    with pytest.raises(ToolError) as e:
        _call(api, "send_message", to=["a@example.com"], subject="s", body="b")
    assert "not known whether this was done" in str(e.value)
    assert "Do not repeat it yet" in str(e.value)


@pytest.mark.parametrize("failure", _LOST, ids=lambda f: type(f).__name__)
def test_a_read_that_failed_says_trying_again_may_work(failure):
    api, _ = _api({"users.labels.list": failure})
    with pytest.raises(ToolError, match="(?i)trying again may work"):
        _call(api, "list_labels")


def test_a_change_google_answers_with_nothing_has_worked():
    api, _ = _api({"users.drafts.delete": ""})
    assert api.delete_draft(draft_id="d1") == {}


def test_free_busy_is_a_read_although_it_is_a_post():
    api, _ = _api({"freebusy.query": TimeoutError()})
    with pytest.raises(ToolError, match="Trying again may work"):
        _call(api, "find_free_time", calendar_ids=["primary"], **DAY)


@pytest.mark.parametrize("failure", [
    httplib2.ServerNotFoundError(), ConnectionRefusedError(), google_auth_exc.TransportError()],
    ids=lambda f: type(f).__name__)
def test_a_change_that_never_left_says_nothing_was_changed(failure):
    api, _ = _api({"users.messages.send": failure})
    with pytest.raises(ApiError, match="nothing was changed"):
        api.send_message(raw="eA")


def test_a_sign_in_that_expires_mid_session_says_how_to_sign_in():
    api, _ = _api({"users.labels.list": google_auth_exc.RefreshError("invalid_grant: secret")})
    with pytest.raises(ToolError, match="Call the `authenticate` tool") as e:
        _call(api, "list_labels")
    assert "secret" not in str(e.value)


@pytest.mark.parametrize("reason,kind", [
    ("userRateLimitExceeded", ApiError), ("insufficientPermissions", AccessError), (None, AccessError)])
def test_a_403_is_a_rate_limit_only_when_google_says_so(reason, kind):
    assert type(_map_http_error(_error(403, "x", reason), changes=True)) is kind


def test_a_403_with_an_unreadable_body_is_a_permission_problem():
    e = _error(403, "x")
    e.content = b"<html>"
    assert type(_map_http_error(e, changes=False)) is AccessError


def test_a_401_and_a_503_on_a_change():
    assert type(_map_http_error(_error(401, "x"), changes=True)) is AuthError
    assert type(_map_http_error(_error(503, "x"), changes=True)) is OutcomeUnknownError


# --- signing in again (#63) -----------------------------------------------------------------------

def test_a_new_sign_in_takes_effect_without_a_restart(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text("first")
    monkeypatch.setattr("csa_google_gmail_calendar.auth.load_cached_credentials",
                        lambda path, required: token.read_text())
    monkeypatch.setattr("csa_google_gmail_calendar.backend.ApiBackend.from_credentials",
                        classmethod(lambda cls, creds: [creds]))

    class _Settings:
        token_path = str(token)
        required_scopes: list[str] = []
    lazy = cli._LazyApiBackend(_Settings())  # type: ignore[arg-type]
    before = lazy._resolve()
    assert lazy._resolve() is before
    token.write_text("somebody else")
    assert lazy._resolve() == ["somebody else"]

    # Within one tool call the account can't change; the next call sees the new one.
    reset = CURRENT_CALL.set(object())
    during = lazy._resolve()
    token.write_text("a third person")
    assert lazy._resolve() is during
    CURRENT_CALL.set(object())
    assert lazy._resolve() == ["a third person"]
    CURRENT_CALL.reset(reset)
    os.unlink(token)
    with pytest.raises(FileNotFoundError):      # it asks again, rather than using the old one
        lazy._resolve()


def test_somebody_signing_in_while_the_old_sign_in_loads(tmp_path, monkeypatch):
    """The old account must not be filed as the new file's version, or it would be kept."""
    token = tmp_path / "token.json"
    token.write_text("alice")

    def load(path, required):
        found = token.read_text()
        if found == "alice":
            token.write_text("bob, meanwhile")
        return found
    monkeypatch.setattr("csa_google_gmail_calendar.auth.load_cached_credentials", load)
    monkeypatch.setattr("csa_google_gmail_calendar.backend.ApiBackend.from_credentials",
                        classmethod(lambda cls, creds: creds))

    class _Settings:
        token_path = str(token)
        required_scopes: list[str] = []
    lazy = cli._LazyApiBackend(_Settings())  # type: ignore[arg-type]
    assert lazy._resolve() == "alice"
    assert lazy._resolve() == "bob, meanwhile"


# --- a change is sent once (#63) --------------------------------------------------------------------

class _Server:
    """A real local server that reads a request, then hangs up: no answer, or a good one."""

    def __init__(self, answers):
        self.received = []
        self._answers = list(answers)
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._socket.getsockname()[1]}/"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        for answer in self._answers:
            conn, _ = self._socket.accept()
            with conn:
                request = conn.recv(65536)
                while b"content-length: " in request.lower() and request.endswith(b"\r\n\r\n"):
                    request += conn.recv(65536)     # the body can come separately
                self.received.append(request.split(b" ")[0].decode())
                if answer:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
        self._socket.close()


def test_the_library_alone_would_send_it_twice():
    """Why `SendOnceHttp` exists. If this ever fails, httplib2 has changed and it can go."""
    server = _Server([False, True])
    httplib2.Http(timeout=5).request(server.url, "POST", body="mail")
    assert server.received == ["POST", "POST"]


def test_a_send_whose_answer_is_lost_is_not_sent_again():
    server = _Server([False, True])
    with pytest.raises(ConnectionResetError):
        SendOnceHttp().request(server.url, "POST", body="mail")
    assert server.received == ["POST"]


def test_a_read_is_still_repeated_and_a_second_change_uses_a_new_connection():
    server = _Server([False, True, True, True])
    http = SendOnceHttp()
    assert http.request(server.url, "GET")[0].status == 200
    assert http.request(server.url, "POST", body="a")[0].status == 200
    assert http.request(server.url, "POST", body="b")[0].status == 200
    assert server.received == ["GET", "GET", "POST", "POST"]


def test_a_refused_connection_is_known_not_to_have_sent():
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    with pytest.raises(ConnectionRefusedError):
        SendOnceHttp().request(f"http://127.0.0.1:{port}/", "POST", body="mail")


def test_reconnecting_to_send_again_is_refused():
    class _Conn:
        sock = object()

        def request(self, *args):
            pass

        def connect(self):
            raise AssertionError("reconnected")
    once = _Once(_Conn())
    once.request("POST", "/")
    for again in (once.connect, lambda: once.request("POST", "/")):
        with pytest.raises(ConnectionResetError):
            again()


def test_a_redirect_is_not_followed():
    assert SendOnceHttp().follow_redirects is False


def test_an_account_switch_during_a_refresh_wins(tmp_path, monkeypatch):
    """The old account is neither written back nor used: the call goes out as the new one."""
    token = tmp_path / "token.json"
    token.write_text("alice")

    class _Creds:
        expired, refresh_token = True, "r"

        def __init__(self, who):
            self.who, self.valid = who, who != "alice"
    monkeypatch.setattr(auth, "_read_cached", lambda *a, **k: _Creds(token.read_text()))
    monkeypatch.setattr(auth, "_refresh", lambda creds: token.write_text("bob signed in"))
    written = []
    monkeypatch.setattr(auth, "_write_token", lambda *a: written.append(a))
    assert auth.load_cached_credentials(str(token), []).who == "bob signed in"
    assert written == [] and token.read_text() == "bob signed in"


def test_signing_out_during_a_refresh_wins(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text("alice")

    class _Expired:
        valid, expired, refresh_token = False, True, "r"
    monkeypatch.setattr(auth, "_read_cached", lambda *a, **k: _Expired())
    monkeypatch.setattr(auth, "_refresh", lambda creds: token.unlink())
    with pytest.raises(AuthError, match="nobody has signed in yet"):
        auth.load_cached_credentials(str(token), [])
    assert not token.exists()


def test_an_account_switch_during_a_terminal_refresh_wins(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text("alice")

    class _Creds:
        expired, refresh_token = True, "r"

        def __init__(self, who):
            self.who, self.valid = who, who != "alice"
    monkeypatch.setattr(auth, "_read_cached", lambda *a, **k: _Creds(token.read_text()))
    monkeypatch.setattr(auth, "_refresh", lambda creds: token.write_text("bob signed in"))
    assert auth.load_credentials("unused.json", str(token), []).who == "bob signed in"
    assert token.read_text() == "bob signed in"


def test_a_sign_in_file_that_never_stops_changing_is_an_error_not_a_crash(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text("x")
    refreshes = []

    class _Expired:
        valid, expired, refresh_token = False, True, "r"

    def refresh(creds):
        refreshes.append(1)
        token.write_text("x" * (len(refreshes) + 1))
    monkeypatch.setattr(auth, "_read_cached", lambda *a, **k: _Expired())
    monkeypatch.setattr(auth, "_refresh", refresh)
    for load in (lambda: auth.load_cached_credentials(str(token), []),
                 lambda: auth.load_credentials("unused.json", str(token), [])):
        refreshes.clear()
        with pytest.raises(AuthError, match="keeps changing"):
            load()
        assert len(refreshes) == 3
