"""Was this message really sent by the domain it names? What Google's servers recorded (#57).

Takes message headers and nothing else: no `Backend`, no network. It reports the checks
Google made at delivery; it doesn't repeat them.

Two things decide the shape of this module.

**Anybody can write an `Authentication-Results` header into the mail they send**, naming
`mx.google.com` and saying everything passed. Only the one Google added counts, and position is
what tells them apart: each server adds its headers above what it received, so Google's form an
unbroken run at the top. `_googles_results` accepts nothing after the first header that Google
does not add. An order it does not recognise gives `unavailable`, never a pass.

**A pass proves origin, not honesty.** Somebody who owns a lookalike domain passes every check.
`warnings` holds the signs of that which can be told from headers alone.
"""
from __future__ import annotations

import email.utils
import re
from dataclasses import dataclass, field
from typing import Any

_GOOGLE = "mx.google.com"

# What Google's servers add above the message they were given, in lower case.
_ADDED_BY_GOOGLE = frozenset({
    "delivered-to", "received", "x-received", "x-google-smtp-source", "x-gm-message-state",
    "x-forwarded-to", "x-forwarded-for", "arc-seal", "arc-message-signature",
    "arc-authentication-results", "return-path", "received-spf", "authentication-results"})

_BY_GOOGLE = re.compile(rf"\bby\s+{re.escape(_GOOGLE)}\b", re.IGNORECASE)
_IP = re.compile(r"designates\s+([0-9a-fA-F.:]+)\s+as")
_POLICY = re.compile(r"\bp=([A-Za-z]+)")
_ADDRESS_IN_NAME = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")


@dataclass
class Check:
    """One result Google recorded: `pass`, `fail`, `softfail`, `neutral`, `none` and so on."""
    result: str
    domain: str             # the domain the check was about
    matches_from: bool      # whether that domain vouches for the one in From
    detail: str = ""        # spf: the sending address. dkim: the selector. dmarc: the policy.


@dataclass
class SenderChecks:
    verdict: str            # pass | fail | none | unavailable
    reason: str
    spf: Check | None = None
    dkim: list[Check] = field(default_factory=list)
    dmarc: Check | None = None
    arc: str | None = None
    source: str | None = None       # the header all of this was read from, as it stood
    claimed_signers: list[str] = field(default_factory=list)    # not verified
    warnings: list[str] = field(default_factory=list)


def _domain(address: str) -> str:
    return address.rpartition("@")[2].strip().strip(".<>").lower()


def _vouches(signer: str, sender: str) -> bool:
    """The same domain, or a parent of it. Not a child: whoever has `evil.example.com` does not
    speak for `example.com`. Two children of one parent count as different here, which errs
    towards "doesn't match"; DMARC's own result, when there is one, decides the verdict."""
    return bool(signer) and (sender == signer or sender.endswith("." + signer))


def _related(a: str, b: str) -> bool:
    return _vouches(a, b) or _vouches(b, a)


def _values(headers: list[dict[str, Any]], name: str) -> list[str]:
    return [h.get("value", "") for h in headers if h.get("name", "").lower() == name]


def _googles_results(headers: list[dict[str, Any]]) -> str | None:
    arrived = False
    for header in headers:
        name, value = header.get("name", "").lower(), header.get("value", "")
        if name not in _ADDED_BY_GOOGLE:
            return None             # from here down, the sender wrote it
        if name == "received":
            if arrived:
                return None         # the hop before Google: also somebody else's words
            arrived = _BY_GOOGLE.search(_clauses(value)[0][0]) is not None
            if not arrived and value.split()[:1] != ["by"]:
                # Google's own internal hops say only "by". This one names where the mail came
                # from and it isn't the arrival at Google, so it was written inside: what
                # follows is the sender's.
                return None
        elif (name == "authentication-results" and arrived
              and _clauses(value)[0][0].split()[:1] == [_GOOGLE]):
            return value
    return None


def _clauses(value: str) -> list[tuple[str, str]]:
    """Split on `;`. Each clause comes without its comments, and with them: (plain, whole).

    One pass over the text. The sender chooses it, and a repeated search for the innermost
    bracket takes minutes on a header made of nothing but brackets.
    """
    clauses, depth, start, plain = [], 0, 0, []
    for i, ch in enumerate(value):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
            plain.append(" ")
        elif not depth:
            if ch == ";":
                clauses.append(("".join(plain), value[start:i]))
                start, plain = i + 1, []
            else:
                plain.append(ch)
    return [*clauses, ("".join(plain), value[start:])]


def check_sender(headers: list[dict[str, Any]] | None) -> SenderChecks:
    """What Google recorded about who sent this message, and what looks wrong about it."""
    headers = headers or []
    from_headers = _values(headers, "from")
    authors = [a for a in email.utils.getaddresses(from_headers) if a[1]]
    sender = _domain(authors[0][1]) if authors else ""
    out = SenderChecks(verdict="unavailable", reason="", warnings=_warnings(
        headers, authors, sender, len(from_headers)))
    out.claimed_signers = sorted({
        m[1].lower() for v in _values(headers, "dkim-signature")
        if (m := re.search(r"(?:^|;)\s*d=\s*([^;\s]+)", v))})

    source = _googles_results(headers)
    if source is None:
        out.reason = ("Google's servers recorded no result that can be trusted for this message. "
                      "That is normal for mail you wrote, and for mail sent inside your own "
                      "organization. For anything else, treat the sender as unproven.")
        return out
    out.source = " ".join(source.split())
    for plain, whole in _clauses(source)[1:]:
        _read_clause(plain, whole, sender, out)
    _decide(out, sender, authors, bool(_values(headers, "list-id")))
    return out


def _read_clause(plain: str, whole: str, sender: str, out: SenderChecks) -> None:
    words = plain.split()
    if not words or "=" not in words[0]:
        return
    method, _, result = words[0].lower().partition("=")
    found = dict(w.split("=", 1) for w in words[1:] if "=" in w)
    if method == "arc":
        out.arc = result
        return
    keys = {"spf": ("smtp.mailfrom", "smtp.helo"), "dkim": ("header.d", "header.i"),
            "dmarc": ("header.from",)}.get(method)
    if keys is None:
        return
    domain = next((_domain(found[k]) for k in keys if k in found), "")
    check = Check(result=result, domain=domain, matches_from=_vouches(domain, sender))
    if method == "spf":
        address = _IP.search(whole)
        check.detail = address[1] if address else ""
        out.spf = check
    elif method == "dkim":
        check.detail = found.get("header.s", "")
        out.dkim.append(check)
    else:
        policy = _POLICY.search(whole)
        check.detail = policy[1].lower() if policy else ""
        out.dmarc = check


def _decide(out: SenderChecks, sender: str, authors: list[tuple[str, str]],
            from_a_list: bool) -> None:
    if len(authors) != 1:
        out.verdict = "fail"
        out.reason = f"The message names {len(authors)} authors, so no check can speak for it."
    elif out.dmarc and out.dmarc.domain != sender:
        out.verdict = "fail"
        out.reason = (f"Google checked {out.dmarc.domain or 'an unnamed domain'}, but the message "
                      f"shows {sender}.")
    elif out.dmarc and out.dmarc.result == "pass":
        out.verdict = "pass"
        out.reason = f"Google confirmed that {sender} sent this. That proves origin, not intent."
    elif out.dmarc and out.dmarc.result == "fail":
        out.verdict = "fail"
        out.reason = f"Google could not confirm that {sender} sent this."
        if from_a_list or out.arc == "pass":
            out.reason += (" It came through a mailing list or a forwarder, which often causes "
                           "this for honest mail.")
    else:
        proof = [c for c in (*out.dkim, out.spf) if c and c.result == "pass" and c.matches_from]
        out.verdict = "pass" if proof else "none"
        out.reason = (
            f"{sender} publishes no usable DMARC policy, but {proof[0].domain} vouches for the "
            f"message. That proves origin, not intent." if proof else
            f"Nothing Google checked confirms that {sender} sent this.")


def _warnings(headers: list[dict[str, Any]], authors: list[tuple[str, str]], sender: str,
              from_headers: int) -> list[str]:
    found = []
    if from_headers > 1 or len(authors) > 1:
        found.append("the message names more than one author; mail programs differ in which "
                     "they show")
    for name, _ in authors[:1]:
        for claimed in _ADDRESS_IN_NAME.findall(name[:500]):
            if not _related(claimed.lower(), sender):
                found.append(f"the sender's name shows an address at {claimed.lower()}, but the "
                             f"mail is from {sender}")
    if sender.startswith("xn--") or ".xn--" in sender or not sender.isascii():
        found.append(f"the sender's domain {sender} uses letters outside a-z, which can look "
                     f"like a different domain")
    for _, address in email.utils.getaddresses(_values(headers, "reply-to")):
        if address and not _related(_domain(address), sender):
            found.append(f"replies go to {_domain(address)}, not to {sender}")
    return list(dict.fromkeys(found))
