"""Every tool, called as a client calls it, against Google's own description of its API (#20).

The other tests call a tool's function directly and answer with what we think Google returns.
Both hid real defects: `authenticate` could not be reached for its whole first release, and every
draft showed as blank. Here nothing about Google is written by us:

- **the request** is built by Google's client library from `specs/`, which refuses a parameter
  the API does not have, and its body is checked against the schema the method accepts;
- **the answer** is generated from the schema the method returns, once with every field and once
  with only the ids, because Google leaves out what is empty;
- **the arguments** come from the tool's own schema. `BY_NAME` holds only the values whose form a
  schema cannot say, such as a date.

It proves that a tool can be reached, sends Google something well formed and copes with the answer.
It does not prove that the tool asks for the right thing or reports it correctly: `trash_email`
calling `untrash` would pass. The tests for each tool do that.

A tool added later is picked up without editing this file, unless it needs a value for `BY_NAME`.
"""
import base64
import functools
import json
import pathlib

import anyio
import httplib2
import pytest
from googleapiclient.discovery import build_from_document
from googleapiclient.http import HttpRequest
from mcp.server.mcpserver.exceptions import ToolError

from csa_google_gmail_calendar import policy
from csa_google_gmail_calendar._attachments import AttachmentPolicy, DownloadPolicy
from csa_google_gmail_calendar.backend import ApiBackend
from csa_google_gmail_calendar.mcp import create_server
from csa_google_gmail_calendar.policy import PolicyBackend

SPECS = {name: json.loads((pathlib.Path(__file__).parent.parent / "specs" / f"{name}-discovery.json")
                          .read_text(encoding="utf-8")) for name in ("gmail-v1", "calendar-v3")}
EVERYTHING = policy.Policy(frozenset(policy.ALL_CAPABILITIES))
#: They reach no Google API: they read this computer, or the server's own settings.
LOCAL = {"authenticate", "auth_status", "logout", "describe_configuration", "demonstration_plan",
         "report_a_problem"}
BY_NAME = {
    "to": ["a@example.com"], "cc": ["b@example.com"], "bcc": ["c@example.com"],
    "attendees": ["a@example.com"], "attachments": ["note.txt"], "filename": "saved.txt",
    "add": ["STARRED"], "remove": ["UNREAD"], "reminders": [{"method": "popup", "minutes": 10}],
    "start": "2026-12-01T10:00:00Z", "end": "2026-12-01T11:00:00Z",
    "time_min": "2026-12-01T00:00:00Z", "time_max": "2026-12-02T00:00:00Z",
    "calendar_ids": ["primary"], "show_as": "free", "response": "accepted", "send_updates": "none",
}
#: Where refusing is the right answer to an item with only an id: an event nobody was invited to,
#: a message that doesn't say who sent it.
REFUSED = {"respond_to_event": "it is not an invitation",
           "reply": "no readable From", "reply_all": "nobody left to send to",
           "draft_reply": "no readable From|nobody left to send to"}
HEADERS = [{"name": n, "value": v} for n, v in (
    ("From", "a@example.com"), ("To", "me@example.com"), ("Subject", "Plan"),
    ("Message-ID", "<1@example.com>"))]


def _methods(node):
    for method in node.get("methods", {}).values():
        yield method["id"], method
    for child in node.get("resources", {}).values():
        yield from _methods(child)


METHODS = {mid: (m, spec["schemas"]) for spec in SPECS.values() for mid, m in _methods(spec)}


def _value(schema, schemas, only_ids, depth=0, name=""):
    """A value of the form `schema` describes. Google writes 64-bit numbers as strings."""
    if "$ref" in schema:
        if depth > 6:                       # a message part contains message parts
            return {}
        schema = schemas[schema["$ref"]]
        if schema["id"] == "MessagePart" and only_ids:
            return {"mimeType": "text/plain", "body": {"size": 0}}
        if schema["id"] == "MessagePart" and depth < 4:
            text = base64.urlsafe_b64encode(b"Hello").decode()
            return {"mimeType": "text/plain", "headers": HEADERS, "body": {"data": text, "size": 5}}
    kind = schema["type"]
    if kind == "object":
        if "additionalProperties" in schema:
            return {"me@example.com": _value(schema["additionalProperties"], schemas, only_ids,
                                             depth + 1)}
        return {k: _value(v, schemas, only_ids, depth + 1, k)
                for k, v in schema.get("properties", {}).items()
                if k != "nextPageToken" and (not only_ids or k in ("id", "threadId") or "$ref" in v)}
    if kind == "array":
        return [_value(schema["items"], schemas, only_ids, depth + 1)]
    if kind == "string":
        return {"byte": "SGVsbG8=", "date-time": "2026-12-01T10:00:00Z", "date": "2026-12-01",
                "int64": "5", "uint64": "5"}.get(
                    schema.get("format"), schema.get("enum", [f"some-{name}"])[0])
    return {"integer": 3, "number": 1.5, "boolean": True, "any": "x"}[kind]


def _misfits(value, schema, schemas, method, where="body"):
    """Where `value` is not what `schema` describes: an unknown field, the wrong type, or a field
    Google says `method` needs."""
    schema = schemas[schema["$ref"]] if "$ref" in schema else schema
    kind = schema["type"]
    if kind == "object" and isinstance(value, dict):
        known, other = schema.get("properties", {}), schema.get("additionalProperties")
        missing = [f"{where}.{k} is missing" for k, v in known.items()
                   if method in v.get("annotations", {}).get("required", []) and k not in value]
        return missing + [m for k, v in value.items() for m in (
            _misfits(v, known.get(k) or other, schemas, method, f"{where}.{k}") if known.get(k) or other
            else [f"{where}.{k} is not a field Google has"])]
    if kind == "array" and isinstance(value, list):
        return [m for v in value for m in _misfits(v, schema["items"], schemas, method, where + "[]")]
    expected = {"string": str, "integer": int, "boolean": bool, "number": (int, float)}.get(kind)
    right = expected and isinstance(value, expected) and (kind == "boolean") == isinstance(value, bool)
    return [] if right else [f"{where} should be {kind}, not {type(value).__name__}"]


@functools.cache             # building the library from `specs/` is the slow part
class _Google:
    """Google's client library over `specs/`, answering from `specs/`."""

    def __init__(self, only_ids):
        self.only_ids, self.sent = only_ids, []
        self.gmail, self.calendar = (
            build_from_document(SPECS[name], http=self, requestBuilder=self._request)
            for name in SPECS)

    def _request(self, http, postproc, uri, method="GET", body=None, headers=None, methodId=None,
                 resumable=None):
        spec, schemas = METHODS[methodId]
        if body is not None:
            assert not (wrong := _misfits(json.loads(body), spec["request"], schemas, methodId)), wrong
        answer = _value(spec["response"], schemas, self.only_ids) if "response" in spec else None
        return HttpRequest(_Answer(answer, self.sent, methodId), postproc, uri, method=method, body=body,
                           headers=headers, methodId=methodId, resumable=resumable)


class _Answer:
    def __init__(self, answer, sent, method):
        self._answer, self._sent, self._method = answer, sent, method

    def request(self, *args, **kwargs):
        self._sent.append(self._method)         # sent, not only built
        if self._answer is None:
            return httplib2.Response({"status": "204"}), b""
        return httplib2.Response({"status": "200"}), json.dumps(self._answer).encode()


def _tools():
    return create_server(None, EVERYTHING)._tool_manager.list_tools()


def _arguments(tool, optional_too):
    def value(name, schema):
        if name in BY_NAME:
            return BY_NAME[name]
        kinds = [s.get("type") for s in schema.get("anyOf", [schema])]
        return {"string": f"some-{name}", "integer": 3, "boolean": True, "array": ["some"]}[kinds[0]]
    return {k: value(k, v) for k, v in tool.parameters.get("properties", {}).items()
            if optional_too or k in tool.parameters.get("required", [])}


@pytest.mark.parametrize("only_ids", [False, True], ids=["full-answer", "ids-only"])
@pytest.mark.parametrize("optional_too", [False, True], ids=["required", "all-arguments"])
@pytest.mark.parametrize("tool", [t for t in _tools() if t.name not in LOCAL],
                         ids=lambda t: t.name)
def test_every_tool_works_against_googles_own_description(tool, optional_too, only_ids, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "in").mkdir()
    (tmp_path / "out" / "note.txt").write_text("hi", encoding="utf-8")
    google = _Google(only_ids)
    google.sent.clear()
    server = create_server(
        PolicyBackend(ApiBackend(google.gmail, google.calendar), EVERYTHING), EVERYTHING,
        attach_policy=AttachmentPolicy(str(tmp_path / "out")),
        download_policy=DownloadPolicy(str(tmp_path / "in")))

    async def run():
        return await server.call_tool(tool.name, _arguments(tool, optional_too))
    if only_ids and (reason := REFUSED.get(tool.name)):
        with pytest.raises(ToolError, match=reason):
            anyio.run(run)
    else:
        assert anyio.run(run).structured_content is not None
    assert google.sent


@pytest.mark.parametrize("tool", [t for t in _tools() if t.name in LOCAL], ids=lambda t: t.name)
def test_every_local_tool_can_be_reached(tool, tmp_path, monkeypatch):
    monkeypatch.setenv("CSA_GGC_TOKEN_PATH", str(tmp_path / "token.json"))
    monkeypatch.delenv("CSA_GGC_CLIENT_SECRETS", raising=False)

    def offline(*args, **kwargs):
        raise OSError("no network in tests")
    monkeypatch.setattr("urllib.request.urlopen", offline)      # report_a_problem asks PyPI

    async def run():
        return await create_server(None, EVERYTHING).call_tool(tool.name, {})
    try:
        assert anyio.run(run).structured_content is not None
    except ToolError as e:
        # The one that can't finish here: there is no Google sign-in file to use.
        assert tool.name == "authenticate" and "client" in str(e), e
