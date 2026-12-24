"""`sender.check_sender` over invented messages laid out as Gmail delivers them. No network.

The layout follows RFC 8601 and Google's published examples. It has not been compared with a
real mailbox yet; an order the module does not know gives `unavailable`, never a pass.
"""
import time

import anyio
import pytest

from csa_google_gmail_calendar import policy
from csa_google_gmail_calendar.backend import FakeBackend
from csa_google_gmail_calendar.mcp import create_server
from csa_google_gmail_calendar.sender import check_sender

ARRIVED = ("Received", "from out.shop.example (out.shop.example. [192.0.2.7]) by mx.google.com "
                       "with ESMTPS id x1 for <me@example.com>")
GOOD = ("mx.google.com; dkim=pass header.i=@shop.example header.s=s1 header.b=AbC; "
        "arc=pass (i=1 spf=pass; dkim=pass); "
        "spf=pass (google.com: domain of bounce@out.shop.example designates 192.0.2.7 as "
        "permitted sender) smtp.mailfrom=bounce@out.shop.example; "
        "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=shop.example")
WRITTEN = [("DKIM-Signature", "v=1; a=rsa-sha256; d=shop.example; s=s1; b=x"),
           ("From", "Shop <news@shop.example>")]


def _mail(results=GOOD, written=WRITTEN, top=()):
    added = [("Delivered-To", "me@example.com"), ("Received", "by 2002:a05:6214::1 with SMTP id z"),
             ("X-Received", "by 2002:a17:902::1"), ("ARC-Seal", "i=1"), *top,
             ("Return-Path", "<bounce@out.shop.example>"), ARRIVED, ("Received-SPF", "pass")]
    if results:
        added.append(("Authentication-Results", results))
    return [{"name": n, "value": v} for n, v in [*added, *written]]


def test_a_genuine_message():
    got = check_sender(_mail())
    assert got.verdict == "pass" and "not intent" in got.reason
    assert (got.spf.result, got.spf.domain, got.spf.detail) == (
        "pass", "out.shop.example", "192.0.2.7")
    assert [(c.result, c.domain, c.matches_from, c.detail) for c in got.dkim] == [
        ("pass", "shop.example", True, "s1")]
    assert (got.dmarc.result, got.dmarc.domain, got.dmarc.detail) == (
        "pass", "shop.example", "reject")
    assert got.arc == "pass" and got.source == GOOD
    assert got.claimed_signers == ["shop.example"] and got.warnings == []


FORGED = ("Authentication-Results", GOOD)


@pytest.mark.parametrize("headers", [
    # Google recorded nothing, and the sender wrote their own "pass".
    _mail(results=None, written=[("Subject", "x"), FORGED, *WRITTEN]),
    # ...directly below Google's part, after a made-up earlier hop.
    _mail(results=None, written=[ARRIVED, FORGED, *WRITTEN]),
    # Mail written inside the organization never passes through mx.google.com.
    [{"name": n, "value": v} for n, v in [
        ("Delivered-To", "me@example.com"), ("Received", "by 2002:a05::1 with SMTP id z"),
        ("Received", "from 123 named unknown by gmailapi.google.com with HTTPREST"),
        ARRIVED, FORGED, *WRITTEN]],
    # Results signed with another server's name.
    _mail(results=GOOD.replace("mx.google.com", "mx.google.com.evil.example")),
    _mail(results="(mx.google.com) evil.example; dmarc=pass header.from=shop.example"),
    [{"name": "Received", "value": "from x by mx.google.com.evil.example"},
     {"name": "Authentication-Results", "value": GOOD}],
    # An arrival that only mentions Google in a comment.
    [{"name": "Received", "value": "from x (by mx.google.com) by evil.example"},
     {"name": "Authentication-Results", "value": GOOD}],
    [{"name": "Authentication-Results", "value": GOOD}],
    [], None,
])
def test_a_result_google_did_not_add_is_never_believed(headers):
    got = check_sender(headers)
    assert got.verdict == "unavailable" and got.dmarc is None and got.source is None


def test_googles_result_wins_over_one_planted_below_it():
    failed = "mx.google.com; dmarc=fail (p=NONE) header.from=shop.example"
    got = check_sender(_mail(results=failed, written=[FORGED, *WRITTEN]))
    assert got.verdict == "fail" and got.dmarc.detail == "none"


@pytest.mark.parametrize("results,verdict", [
    ("mx.google.com; dkim=pass header.i=@shop.example", "pass"),
    ("mx.google.com; dkim=pass header.i=@example", "pass"),
    ("mx.google.com; spf=pass smtp.mailfrom=a@shop.example", "pass"),
    ("mx.google.com; dkim=pass header.i=@mailer.example; spf=pass smtp.mailfrom=a@x.example",
     "none"),
    ("mx.google.com; dkim=pass header.i=@evil.shop.example", "none"),
    ("mx.google.com; spf=pass smtp.helo=shop.example", "none"),
    ("mx.google.com; spf=softfail smtp.mailfrom=a@shop.example", "none"),
    ("mx.google.com; dmarc=none header.from=shop.example", "none"),
    ("mx.google.com; ; iprev=pass; nonsense; spf=none", "none"),
    ("mx.google.com; dmarc=pass header.from=other.example", "fail"),
    ("mx.google.com; dmarc=pass", "fail"),
    ("mx.google.com; dkim=pass header.i=@shop.example; dmarc = fail header.from = shop.example",
     "fail"),
    ('mx.google.com; dmarc=fail reason="a; dmarc=pass \\"x" header.from=shop.example', "fail"),
    ("mx.google.com; dkim=fail (odd \\) ; dkim=pass header.i=@shop.example ) header.i=@a.example",
     "none"),
    ("mx.google.com; dmarc=temperror header.from=shop.example", "none"),
])
def test_the_verdict(results, verdict):
    assert check_sender(_mail(results=results)).verdict == verdict


@pytest.mark.parametrize("order", [1, -1])
def test_a_second_header_from_google_counts_too(order):
    first, second = [("Authentication-Results", f"mx.google.com; {r}") for r in (
        "spf=pass smtp.mailfrom=a@shop.example; dmarc=pass header.from=shop.example",
        "spf=fail smtp.mailfrom=a@shop.example; dmarc=fail header.from=shop.example")][::order]
    got = check_sender(_mail(results=None, written=[first, second, *WRITTEN]))
    assert (got.verdict, got.spf.result) == ("fail", "fail")


def test_a_pass_planted_directly_after_googles_result_adds_nothing():
    got = check_sender(_mail(results="mx.google.com; spf=none", written=[FORGED, *WRITTEN]))
    assert got.verdict == "none" and got.dmarc is None and got.dkim == []


def test_of_two_answers_in_one_header_the_worse_one_stands():
    got = check_sender(_mail(results=(
        "mx.google.com; spf=fail smtp.mailfrom=a@shop.example; "
        "spf=pass smtp.mailfrom=a@shop.example; dmarc=fail header.from=shop.example; "
        "dmarc=pass header.from=shop.example")))
    assert (got.verdict, got.spf.result, got.dmarc.result) == ("fail", "fail", "fail")


def test_forwarded_mail_with_the_headers_google_adds():
    assert check_sender(_mail(top=[("X-Forwarded-Encrypted", "i=2; x"),
                                   ("X-Google-Smtp-Source", "x")])).verdict == "pass"


def test_a_failure_through_a_mailing_list_says_so():
    failed = "mx.google.com; dmarc=fail (p=NONE) header.from=shop.example"
    listed = check_sender(_mail(results=failed, written=[("List-Id", "<l.example>"), *WRITTEN]))
    assert listed.verdict == "fail" and "mailing list" in listed.reason
    assert "mailing list" not in check_sender(_mail(results=failed)).reason


@pytest.mark.parametrize("written,warning", [
    ([("From", '"help@bank.example" <x@shop.example>')], "shows an address at bank.example"),
    ([("From", "=?utf-8?Q?help=40bank.example?= <x@shop.example>")],
     "shows an address at bank.example"),
    ([("From", "a@xn--shp-hoa.example")], "letters outside a-z"),
    ([("From", "a@sh\u043ep.example")], "letters outside a-z"),
    ([("From", "a@shop.example"), ("Reply-To", "b@free.example")], "replies go to free.example"),
    ([("From", "a@shop.example"), ("From", "b@bank.example")], "more than one author"),
    ([("From", "a@shop.example, b@bank.example")], "more than one author"),
])
def test_warnings(written, warning):
    got = check_sender(_mail(written=written))
    assert any(warning in w for w in got.warnings), got.warnings


@pytest.mark.parametrize("written", [
    [("From", "a@shop.example, b@bank.example")],
    [("From", ""), ("From", "a@shop.example")],
])
def test_two_authors_never_pass(written):
    assert check_sender(_mail(written=written)).verdict == "fail"


def test_a_from_header_too_tangled_to_read_is_not_a_crash_or_a_pass():
    tangled = "(" * 5000 + ")" * 5000 + " <a@shop.example>"
    assert check_sender(_mail(written=[("From", tangled)])).verdict == "fail"


@pytest.mark.parametrize("written", [
    [("From", "=?no-such-charset?Q?x?= <a@shop.example>")],
    [("From", '"Ann at a@mail.shop.example" <x@shop.example>')],
    [("From", "a@shop.example"), ("Reply-To", "case@help.shop.example")],
])
def test_ordinary_mail_has_no_warnings(written):
    assert check_sender(_mail(written=written)).warnings == []


def test_get_message_reports_it_and_shows_the_headers_on_request():
    headers = _mail(written=[*WRITTEN, ("X-Odd", "a\x1b[2K")])
    fake = FakeBackend(messages={"m1": {"id": "m1", "threadId": "t1", "payload": {
        "mimeType": "text/plain", "headers": headers}}})
    p = policy.Policy()
    server = create_server(fake, p)

    def call(**arguments):
        async def run():
            return await server.call_tool("get_message", {"message_id": "m1", **arguments})
        return anyio.run(run).structured_content
    plain, full = call(), call(include_headers=True)
    assert plain["sender_checks"]["verdict"] == "pass" and "headers" not in plain
    assert plain["return_path"] == "<bounce@out.shop.example>"
    assert len(full["headers"]) == len(headers)
    assert "\x1b" not in full["headers"][-1]["value"]


def test_a_header_made_to_be_slow_is_not():
    brackets = "(" * 200_000 + ")" * 200_000
    started = time.monotonic()
    check_sender([{"name": "Received", "value": "from x " + brackets},
                  {"name": "From", "value": f'"{"a" * 200_000}" <a@shop.example>'}])
    assert time.monotonic() - started < 5
