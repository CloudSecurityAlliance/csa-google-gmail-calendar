"""OAuth installed-app flow, and the scope set derived from which capabilities are enabled.

Ported from ../csa-google-workspace/src/csa_google_workspace/auth.py (471 lines), a shipped,
audited OAuth implementation for the same provider — the cached-token reading, re-consent
detection, and token-file hardening below are that project's, carried across with the
reasoning that produced them intact.

It diverges from the source in three deliberate places, each called out where it happens:

1. `scopes_for` takes the `enabled` capability set this server derives from `policy.py`, not a
   `read_only: bool`. The sibling project's `CSA_GW_READ_ONLY` posture flag and its
   `has_write_scope` / dual-cache-file machinery are dropped entirely — this project already
   has a finer-grained mechanism (the capability set) that supersedes a single on/off flag, and
   `policy.PolicyBackend` is what refuses a call the granted OAuth scopes would technically
   still allow. See carry-forward-task-9.md for why `_CAPABILITY_SCOPES` requests more than
   `scopes.narrowest()` would compute for some methods: the narrowest listed scope for a
   Discovery method is what the API accepts for THAT method alone, not what this server should
   request across everything a capability turns on, and two of the narrowest answers
   (`calendar.events.public.readonly`, `calendar.events.owned`) are useless for how this server
   actually calls Calendar.
2. `needs_reconsent` replaces the source's Drive-shaped ".readonly"-suffix trick, because that
   trick cannot express Gmail's naming, with a check against `_SUBSUMES`/`_IMPLIES` — a small,
   hand-declared, transitively-closed table of genuine scope dominance, NOT a `scopes.RANK`
   comparison (an earlier version of this function used RANK and was wrong; see the function's
   own docstring for the four pairs that proved it).
3. `_write_token` writes atomically (temp file + `os.replace`), where the source truncates the
   real file in place. This one is a genuine fix rather than a port choice — the source project
   should get it too; see `_write_token`'s docstring.
"""
from __future__ import annotations

import errno
import json
import os
import subprocess  # nosec B404 - icacls only, fixed argv, no shell; see `_harden`
import sys
import tempfile

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from . import policy, scopes
from .exceptions import AuthError

_BASE = "https://www.googleapis.com/auth/"

# Spec §4 / carry-forward-task-9.md: the scope EACH capability should REQUEST, which is not
# always the narrowest scope `scopes.narrowest()` would compute for a single Discovery method.
# The two answer different questions — narrowest() says what the API's own scope list would
# accept for one method considered alone; this map says what this server should request given
# everything one capability turns on. They diverge because the narrowest scope for an isolated
# method can be useless in how this server actually calls it: `events.get`'s narrowest listed
# scope is `calendar.events.public.readonly`, which cannot read a private (i.e. almost every
# real) calendar; `events.insert`'s is `calendar.events.owned`, which 403s on `respond_to_event`
# patching an event somebody ELSE organised — exactly the path that method exists for. So the
# check this map has to satisfy is never equality against the narrowest-scope column: it is
# that every scope below is ranked in `scopes.RANK`, and that for every method a capability
# gates (`policy._GATES`), that method's ACCEPTED scopes (`analysis/operation-inventory.csv`)
# intersect the scopes the capability actually REQUESTS below. `tests/test_auth.py` asserts the
# first half (every scope here is a real, ranked scope). The second half USED TO be "verified
# by hand ... and not re-derived at runtime" - that sentence is why `get_calendar` (fix round 2,
# item 3) shipped unauthorisable under every capability combination: a hand check done once,
# silently, is a check that stops being done the next time this map changes. It is now derived,
# in `tests/test_scope_coverage.py::test_every_gated_method_can_be_authorised_by_its_capability`,
# which loads the CSV itself rather than the Discovery documents, so "would require loading the
# Discovery documents into this module" was never actually a reason not to derive it.
_CAPABILITY_SCOPES: dict[str, tuple[str, ...]] = {
    policy.MAIL_READ:       (f"{_BASE}gmail.readonly",),
    policy.MAIL_WRITE:      (f"{_BASE}gmail.modify",),
    # Fix round 2: `gmail.send` alone cannot authorize `send_draft` (`drafts.send` per
    # `analysis/operation-inventory.csv` accepts only `mail.google.com`/`gmail.compose`/
    # `gmail.modify` - never `gmail.send`), so a MAIL_SEND-only deployment offered that tool
    # and it 403'd on every call. `gmail.compose` is added so the capability that gates
    # `send_draft` (see `policy._GATES`) also requests a scope that can actually call it.
    policy.MAIL_SEND:       (f"{_BASE}gmail.send", f"{_BASE}gmail.compose"),
    policy.MAIL_DELETE:     ("https://mail.google.com/",),
    # Fix round 2: `calendar.calendars.readonly` added - `calendars.get` (`get_calendar`)
    # accepts only `calendar`/`calendar.app.created`/`calendar.calendars`/
    # `calendar.calendars.readonly`/`calendar.readonly`, none of which this map previously ever
    # requested, so `get_calendar` could not be authorised under ANY capability combination.
    # Found by the derived coverage check in `tests/test_scope_coverage.py`
    # (`test_every_gated_method_can_be_authorised_by_its_capability`), which intersects every
    # `policy._GATES` method's accepted-scopes column against what its gating capability
    # requests and fails naming any method whose intersection is empty - the check the old
    # hand-verified-once comment on this map could not catch when this map itself was wrong.
    policy.CALENDAR_READ:   (f"{_BASE}calendar.events.readonly",
                             f"{_BASE}calendar.calendarlist.readonly",
                             f"{_BASE}calendar.calendars.readonly",
                             f"{_BASE}calendar.freebusy"),
    policy.CALENDAR_WRITE:  (f"{_BASE}calendar.events",),
    policy.CALENDAR_DELETE: (f"{_BASE}calendar.events",),
}


# Fix round 1, item 1: two capabilities can each contribute a scope where one is a strict
# superset of the other — MAIL_READ's `gmail.readonly` is wholly contained in MAIL_WRITE's
# `gmail.modify` ("the whole mailbox, short of permanent delete" — scopes.py's own comment on
# it); CALENDAR_READ's `calendar.events.readonly` is wholly contained in CALENDAR_WRITE's/
# CALENDAR_DELETE's `calendar.events`. Requesting both grants nothing the broader one doesn't
# already grant, and it shows up on the one screen a user actually reads: the OAuth consent
# screen lists every scope requested, so a redundant entry is a second line asking for
# something the enabled capabilities do not need — exactly the over-declaration spec §4
# criticises both official Google servers for, done in miniature.
#
# This is deliberately NOT derived from `scopes.RANK` alone. `scopes.py`'s own docstring warns
# that RANK is a totalisation of only a PARTIAL order — it exists so `narrowest()` can pick
# among OR-alternative candidates for one Discovery method, not to answer "does A grant
# everything B does" for two arbitrary ranked scopes. `gmail.send` sits between
# `gmail.readonly` and `gmail.modify` in RANK, but Google gives sending its own scope
# deliberately: `gmail.modify` does NOT include it, so a rank-order collapse ("drop anything
# ranked below the highest scope present") would incorrectly drop `gmail.send` whenever
# `gmail.modify` is also requested. Likewise `calendar.freebusy` ranks below `calendar.events`
# but is not implied by it — free/busy is a distinct, narrower read than the full event body.
# So the facts below are declared, not inferred, and checked against `scopes.RANK` only as
# a sanity bound: the dominant scope must genuinely outrank what it dominates, which would
# catch a typo'd or swapped pair at import time rather than at a consent screen. RANK is used
# for NOTHING ELSE in this module — see the fix-round-2 note on `needs_reconsent` for why a
# `RANK >=` comparison is exactly the wrong tool for "does A grant everything B does", and why
# reaching for it a second time in this file was the bug that note fixes.
#
# `https://mail.google.com/` (MAIL_DELETE) is Gmail's full-access scope and strictly contains
# both `gmail.modify` and `gmail.send` — Google's own consent-screen text for it is "Read,
# compose, send, and permanently delete all your email from Gmail", which already says
# everything `gmail.modify`/`gmail.send` would say beside it. `gmail.modify` in turn dominates
# `gmail.compose`: every method `analysis/operation-inventory.csv` lists as accepting
# `gmail.compose` also lists `gmail.modify` (checked for all of them, not assumed), so nothing
# is reachable with compose that modify cannot also reach.
#
# `gmail.send` is declared separately and NOT folded into `gmail.modify`'s entry: Google gives
# sending its own scope deliberately, and `gmail.modify` does not grant it (confirmed during
# review) even though a pure "which methods accept this scope" reading of the CSV would suggest
# otherwise for the one row (`messages.send`) where both appear together — that CSV signal is
# necessary but not sufficient for dominance, which is exactly why this whole table is hand
# declared rather than derived from either RANK or the CSV.
_SUBSUMES: dict[str, tuple[str, ...]] = {
    f"{_BASE}gmail.modify": (f"{_BASE}gmail.readonly", f"{_BASE}gmail.compose"),
    f"{_BASE}calendar.events": (f"{_BASE}calendar.events.readonly",),
    "https://mail.google.com/": (f"{_BASE}gmail.modify", f"{_BASE}gmail.send"),
}
# An import-time sanity check on a declared ordering, not a security control - and not the
# only thing pinning it: `tests/test_auth.py::test_subsumes_table_is_internally_consistent_
# with_rank` asserts the identical invariant as a real test, which `python -O` cannot strip
# (confirmed: this assert is gone under -O and that test still catches a violation).

for _dominant, _dominated in _SUBSUMES.items():
    for _d in _dominated:
        assert scopes.RANK[_dominant] > scopes.RANK[_d], (  # nosec B101
            f"{_dominant!r} must outrank {_d!r} in scopes.RANK to be declared as subsuming it")
del _dominant, _dominated, _d


def _close_subsumption(table: dict[str, tuple[str, ...]]) -> dict[str, frozenset[str]]:
    """Transitive closure of `table`: for each scope, every scope it dominates directly OR
    through a chain (`mail.google.com` dominates `gmail.modify`, which dominates
    `gmail.readonly`, so `mail.google.com` must be recorded as dominating `gmail.readonly` too,
    even though `_SUBSUMES` never says so directly).

    Fix round 2, item 5: this is what makes both `scopes_for`'s collapse and
    `needs_reconsent`'s implication check ORDER-INDEPENDENT. The bug this replaces computed
    `scopes_for`'s collapse by walking `_SUBSUMES.items()` and testing "is the dominant
    scope STILL in the wanted set" one entry at a time - so if `mail.google.com`'s entry ran
    before `gmail.modify`'s (dict order, not sorted), it removed `gmail.modify` from `wanted`
    first, and `gmail.modify`'s own entry then saw its dominant scope already gone and skipped
    `gmail.readonly` - correct only by accident of insertion order. Computing the full closure
    ONCE, then testing every present scope against it independently, removes the ordering
    dependency entirely: which key of `_SUBSUMES` iterates first no longer matters, because
    each scope's closure already contains everything it transitively dominates.
    """
    closure: dict[str, set[str]] = {k: set(v) for k, v in table.items()}
    changed = True
    while changed:
        changed = False
        for dominated in closure.values():
            extra: set[str] = set()
            for d in dominated:
                extra.update(closure.get(d, ()))
            if not extra <= dominated:
                dominated.update(extra)
                changed = True
    return {k: frozenset(v) for k, v in closure.items()}


_IMPLIES: dict[str, frozenset[str]] = _close_subsumption(_SUBSUMES)


def scopes_for(enabled: frozenset[str]) -> list[str]:
    """Spec §4: the scopes the ENABLED capabilities need, nothing more.

    Both official servers over-declare — Gmail advertises the full-mailbox scope while
    shipping no permanent-delete tool. A client granting the declared set grants more than
    the tools can exercise, and this is the function that stops us doing the same. The
    per-capability union in `_CAPABILITY_SCOPES` can still contain one scope that a broader
    one already covers (see `_SUBSUMES`/`_IMPLIES`); this collapses those before the set
    reaches a consent screen, request URL, or manifest.

    The collapse is order-independent (fix round 2, item 5): every PRESENT scope contributes
    its own dominated set from `_IMPLIES` to one pooled `dominated` set, which is then
    subtracted from `wanted` in a single pass — nothing is tested against a set that other
    entries may have already mutated.
    """
    wanted: set[str] = set()
    for capability in sorted(enabled):
        wanted.update(_CAPABILITY_SCOPES.get(capability, ()))
    dominated: set[str] = set()
    for scope in wanted:
        dominated.update(_IMPLIES.get(scope, ()))
    return sorted(wanted - dominated)


def needs_reconsent(granted: list[str], required: list[str]) -> bool:
    """A required scope is satisfied by an identical grant, or by a granted scope that
    `_IMPLIES` it — e.g. a granted `gmail.modify` satisfies a required `gmail.readonly`, and a
    granted `calendar.events` satisfies a required `calendar.events.readonly`.

    PORT NOTE (task 9, see task-9-report.md): the source project (csa-google-workspace)
    detected this by stripping a literal ".readonly" suffix and checking whether the bare
    base ("drive.readonly" -> "drive") was granted — which is exactly Drive's own read-only/
    read-write naming convention, and only that convention. Gmail does not follow it: its
    read-write scope is `gmail.modify`, not `gmail` (stripping ".readonly" from
    "gmail.readonly" yields "gmail", which Google does not issue as a scope), so the string
    trick silently never fires for Gmail — this project's own required test (a granted
    `gmail.modify` must satisfy a required `gmail.readonly`) fails under a verbatim port. The
    RULE this function encodes is unchanged from the source and is the one task-9-brief.md
    names ("a granted read-write scope satisfies a required read-only one"); only the
    MECHANISM changes.

    FIX ROUND 2, ITEM 1/2 (Critical) — that mechanism was, briefly, `scopes.RANK` comparison
    (`RANK[granted] >= RANK[required]` within one api family), and it was WRONG: RANK is a
    totalised PARTIAL order (this file's own `_SUBSUMES` comment says so, forty lines above
    where the bug lived), so "ranks higher" does not mean "grants everything the lower one
    does". Four pairs proved it fails open on a whole-mailbox bearer credential:

        granted gmail.modify          required gmail.send                     -> wrongly "satisfied"
        granted calendar.events       required calendar.freebusy              -> wrongly "satisfied"
        granted calendar.events       required calendar.calendarlist.readonly -> wrongly "satisfied"
        granted gmail.settings.basic  required gmail.readonly                 -> wrongly "satisfied"

    The first two are the exact pairs `_SUBSUMES` was built to keep separate from `gmail.modify`/
    `calendar.events` (`gmail.send` and `calendar.freebusy` are each declared as NOT dominated),
    and the RANK check re-derived the wrong answer from the same rank integers `_SUBSUMES`
    exists to override. `tests/test_auth.py` parametrizes over all four pairs (and the genuine
    implications, including the transitive `mail.google.com` ⟹ `gmail.readonly`) so this cannot
    regress silently again. RANK is not used here any more, at all — it is reserved for what
    `_SUBSUMES`'s own sanity-bound assertion already uses it for (import-time: a declared
    dominant scope must outrank what it dominates), never for a live credential-sufficiency
    decision. A scope outside `_IMPLIES` (unranked, or one this project simply does not request)
    cannot be reasoned about this way and always falls through to "needs reconsent" — the
    conservative direction.
    """
    granted_set = set(granted or [])
    for scope in required:
        if scope in granted_set:
            continue
        if any(scope in _IMPLIES.get(g, ()) for g in granted_set):
            continue  # a granted scope that DECLARED-dominates this one (see `_SUBSUMES`)
        return True
    return False


#: The two ways a person can sign in, in the order to try them. Shared, so that no message
#: tells somebody to run something that is not a command (#54). `--force` because the cached
#: token can look usable and still have been refused by Google.
SIGN_IN_AGAIN = ("Call the `authenticate` tool with force=true, or run `csa-google-gmail-calendar login "
                 "--force` in a terminal, then try again.")


class ScopesMissingError(AuthError):
    """A cached token exists and is loadable, but is short of scopes.

    Its own type, not a message, because the CALLER needs to word things differently: "your
    login is fine but one scope short" is a different instruction from "you have not logged in",
    and the fix is the same command while the explanation is not. `scopes` is the difference,
    shortened to leaf names for reading - the full URLs are noise in a terminal.
    """

    def __init__(self, missing: list[str]) -> None:
        self.scopes = list(missing)
        leaves = ", ".join(s.rsplit("/", 1)[-1] for s in self.scopes)
        super().__init__(
            f"cached credentials lack {len(self.scopes)} required scope(s): {leaves}. The token "
            f"itself is present and valid - it was issued before this version needed that "
            f"scope - so this is a re-consent, not a lost login. {SIGN_IN_AGAIN}")


def _read_cached(token_path: str, required: list[str], *,
                 explain_missing_scopes: bool = False) -> Credentials | None:
    """The token cache, or None if absent / scope-stale — both meaning 'consent is needed'.

    `explain_missing_scopes` picks which of two callers is asking, and they genuinely want
    opposite things:

    * the **interactive** path (`load_credentials`) treats a scope-short token as "go and get
      consent" and falls through to the browser flow, so it wants a bare `None`. Raising here
      broke that fallback, which is why this is a flag rather than a change of behaviour;
    * the **non-interactive** path (`load_cached_credentials`, the stdio MCP server) cannot
      prompt, so `None` becomes a message a human reads — and it must say the token is present
      and one scope short rather than absent.
    """
    if not os.path.exists(token_path):
        return None
    try:
        creds = Credentials.from_authorized_user_file(token_path)
    except (ValueError, GoogleAuthError) as e:
        # Generic message: don't interpolate the cause (may echo token material). The
        # original is preserved via `from e` for debugging (#19).
        raise AuthError("could not load cached credentials. " + SIGN_IN_AGAIN) from e
    granted = list(creds.scopes or [])
    missing = [s for s in required if s not in set(granted)]
    if missing and explain_missing_scopes:
        # NAME THE MISSING SCOPES. Returning a bare None here was the whole of the defect: a
        # token that is present, valid, and one scope short is indistinguishable from no token
        # at all, and the caller's message then said "no usable token" about a file sitting
        # right there. Every scope this server adds in a future release does this again.
        raise ScopesMissingError(missing)
    if missing:
        return None                     # interactive caller: fall through to consent
    return creds


def _refresh(creds: Credentials) -> None:
    try:
        creds.refresh(Request())
    except (ValueError, GoogleAuthError) as e:
        # Fix round 1, item 3: a revoked or expired refresh token is the single most common
        # way a working setup stops working (the user revoked app access, an admin action, a
        # password change), and the remedy is the same regardless of which of those it was:
        # authenticate again. Say so, rather than leaving the caller with only "could not
        # refresh" and no next step. Still generic and still doesn't interpolate `e` - the
        # remedy costs nothing to state and carries no token material, unlike the cause would.
        raise AuthError(
            "could not refresh cached credentials - the sign-in has expired or was revoked. "
            + SIGN_IN_AGAIN) from e


_WINDOWS = os.name == "nt"

# The principals an owner-only file may name on Windows. The current user, plus the two
# root-equivalents: excluding SYSTEM or Administrators would stop nothing, because an
# administrator can take ownership of any file - exactly as `root` reads a 0o600 file on POSIX.
# Tolerating them is therefore the faithful analogue of 0o600, not a concession.
#
# What does the discriminating work is the INHERITANCE test below, not this set. A file that
# merely sits in a well-permissioned directory carries those same three principals as INHERITED
# ACEs (marked `(I)` by icacls), and an inherited ACL is the directory's, not ours - it changes
# the moment the file moves or the directory is re-permissioned. So "no inherited ACEs" is what
# separates a file we hardened from one that happens to be somewhere safe, and without it this
# predicate would answer True for every freshly created file and never fail.
_WINDOWS_ROOT_EQUIVALENTS = ("NT AUTHORITY\\SYSTEM", "BUILTIN\\Administrators")


def _current_windows_principal() -> str:
    return f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")


def _icacls(*args: str) -> subprocess.CompletedProcess:
    # Fixed argv, no shell, and every path is one this process constructed.
    return subprocess.run(["icacls", *args], capture_output=True, text=True,  # nosec B603 B607
                          check=False)


def file_is_owner_only(path: str) -> bool | None:
    """Is `path` readable only by the user who owns it? `None` when that cannot be determined.

    Asked as a QUESTION rather than asserted as `0o600`, because `0o600` is the POSIX *answer*
    and hard-coding it is how the Windows gap survived: `chmod` there sets only the read-only
    bit, so `os.stat` keeps reporting `0o666` however often you harden the file.

    `None` is not `False`. A file that is absent, or an `icacls` that could not run, is *unknown*,
    and reporting unknown as protected is the dangerous direction - the same asymmetry
    `labels.py` and `_inventory.py` are built on.
    """
    if not os.path.exists(path):
        return None
    if not _WINDOWS:
        return os.stat(path).st_mode & 0o077 == 0
    acl = _read_acl(path)
    if acl is None:
        return None
    principals, inherited = acl
    if inherited:
        return False                # an inherited ACE: the ACL is the directory's, not ours
    if not principals:
        return None                 # icacls said nothing we could read; unknown, not secure
    return not _strays(principals)


def _read_acl(path: str) -> tuple[list[str], bool] | None:
    """(explicit principals, any inherited ACE) from icacls, or None if it could not be read.

    One parser, because `file_is_owner_only` and `_harden` ask the same question of the same
    output and a second copy is how they would drift apart.
    """
    result = _icacls(path)
    if result.returncode != 0:
        return None
    principals: list[str] = []
    inherited = False
    for raw in result.stdout.splitlines():
        line = raw.removeprefix(path).strip()
        if not line or line.startswith("Successfully processed"):
            continue
        if "(I)" in line:
            inherited = True
            continue
        # `DOMAIN\user:(F)` - rsplit, because a principal itself contains no colon but a path
        # prefix would. Everything after the last colon is the rights mask.
        principals.append(line.rsplit(":", 1)[0].strip())
    return principals, inherited


def _is_own_logon_session(principal: str) -> bool:
    r"""Is this the LOGON SESSION SID - the owner's own session, not a third party?

    Windows puts `S-1-5-5-<x>-<y>` in the default DACL of files created by some processes, and
    icacls displays it as `NT AUTHORITY\LogonSessionId_0_<id>`. Whether it appears depends on the
    creating process's token: measured 2026-09-15 on one machine, a file created by a process
    launched from PowerShell carries it and the same code from Git Bash does not.

    **It is tolerated rather than removed, and the reason is what it identifies.** A logon session
    SID is held by exactly the processes in ONE interactive logon of ONE user - it is strictly
    NARROWER than "the owner", not wider, so it grants nothing the owner does not already have.
    It also cannot outlive its usefulness to anyone else: the next logon gets a different SID, so
    a stale ace grants nothing at all.

    And it could not be removed even if we wanted to. `icacls /remove:g` on that display name
    fails with **1332, ERROR_NONE_MAPPED** - the name does not resolve back to a SID - which is
    itself the evidence that it is not an ordinary principal. Trying and failing silently is what
    this codebase calls a fallback that drops the property (CLAUDE.md invariant 12), so the
    decision is made explicitly here instead.
    """
    return principal.upper().startswith("NT AUTHORITY\\LOGONSESSIONID_")


def _strays(principals: list[str]) -> list[str]:
    """Principals on the ACL that are neither the owner, a root-equivalent, nor its own session."""
    allowed = {_current_windows_principal().lower(),
               *(p.lower() for p in _WINDOWS_ROOT_EQUIVALENTS)}
    return [p for p in principals
            if p.lower() not in allowed and not _is_own_logon_session(p)]


def _unexpected_principals(path: str) -> list[str]:
    acl = _read_acl(path)
    return _strays(acl[0]) if acl else []


def _harden(path: str, fd: int | None = None) -> None:
    """Restrict `path` to its owner, by whatever mechanism the platform actually has.

    On Windows `chmod`/`fchmod` are no-ops for the owner/group/other bits, so the POSIX calls
    below "succeeded" while changing nothing - `THREAT_MODEL.md` T5 cited them as its mitigation
    and on Windows the evidence did not hold. `icacls /inheritance:r /grant:r <user>:F` is the
    real equivalent: it drops the inherited ACL and leaves exactly one ACE.
    """
    if _WINDOWS:
        result = _icacls(path, "/inheritance:r", "/grant:r", f"{_current_windows_principal()}:F")
        # AND THEN REMOVE WHATEVER ELSE IS THERE. `/inheritance:r` drops only INHERITED aces and
        # `/grant:r` replaces only the ace for the principal named, so anything explicit that
        # Windows itself put on the file SURVIVES BOTH. The process default DACL is the source:
        # launched from PowerShell a new file carries `NT AUTHORITY\LogonSessionId_0_<id>:(RX)`,
        # launched from Git Bash it does not. Measured 2026-09-15, same machine, same code.
        #
        # So without this the resulting ACL depended on which shell started the process - and a
        # security mechanism whose outcome varies with the parent's token is not one. Removing
        # the strays makes `_harden` deterministic, which is the property being bought here.
        # SYSTEM and Administrators are left alone: excluding them stops nothing (an admin takes
        # ownership, exactly as root reads a 0o600 file) and removing SYSTEM breaks backup and AV.
        if result.returncode == 0:
            for principal in _unexpected_principals(path):
                _icacls(path, "/remove:g", principal)
        if result.returncode != 0:
            # Warn rather than refuse: failing the write would leave a user unable to log in at
            # all because an ACL tool was unavailable, and they would still have no token. The
            # warning goes to stderr, which is safe under stdio (only stdout carries JSON-RPC).
            print(f"Warning: could not restrict {path} to your account; it inherits the "
                  f"directory's permissions. icacls said: {result.stderr.strip() or 'nothing'}",
                  file=sys.stderr)
    elif fd is not None and hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)
    else:
        # A DIRECTORY NEEDS THE EXECUTE BIT. 0o600 on a directory is not "tighter", it is
        # unusable - nothing can traverse into it, including us on the next call. The Windows
        # branch above has no such distinction, which is exactly why it is easy to lose here:
        # a Windows-only test run cannot reach this line at all.
        os.chmod(path, 0o700 if os.path.isdir(path) else 0o600)


def _refuse_symlink(path: str) -> None:
    """Explicit symlink check, because `O_NOFOLLOW` does not exist on Windows.

    The old guard was `getattr(os, "O_NOFOLLOW", 0)` - which on Windows is `| 0`, so the flag
    read as present and the defence was absent. This check is NOT a replacement: on POSIX
    `O_NOFOLLOW` is still passed and is the atomic one. This is racy by construction (the link
    can appear between the check and the open) and only narrows the window on the platform that
    has no atomic option at all. Windows symlinks and junctions are both reparse points and
    `os.path.islink` reports both.
    """
    if os.path.islink(path):
        raise OSError(errno.ELOOP, "refusing to write the token through a symlink", path)


def _stored_client_project(token_path: str) -> str | None:
    """The `client_project` already recorded in `token_path`, or `None`.

    Best-effort, never raises: a missing file, unreadable file, or file without that key all
    read as `None`. Exists so a rewrite that does not know the OAuth client in hand - a token
    refresh, which carries only the token itself - does not silently ERASE a project id an
    earlier write recorded. Read the CURRENT on-disk content, before it is replaced.
    """
    try:
        with open(token_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    project = data.get("client_project") if isinstance(data, dict) else None
    return str(project) if project else None


def _write_token(token_path: str, creds: Credentials, client_project: str | None = None) -> None:
    """Write the token cache, atomically.

    `client_project` records which Google Cloud project issued this token - see
    `client_project_id`'s docstring for why that is not a secret - so a cached credential can
    be traced to its origin later even without the client-secrets file that produced it still
    being present. `Credentials.to_json()` only serialises the fields the `Credentials` class
    itself knows about, so this key is added onto that JSON afterward rather than being a
    `Credentials` attribute. When the caller does not have a project id in hand - a refresh
    path that owns only the token, not the client-secrets file - whatever project id
    `token_path` already recorded is carried forward (`_stored_client_project`) rather than
    dropped: without that, the field would vanish on the very first refresh.

    Fix round 1, item 2 — DIVERGES from `csa-google-workspace` and should be backported there.
    The source project opens `token_path` directly with `O_TRUNC`, which is not atomic: a
    second process reading the same file mid-write (two MCP clients configured to share one
    token path, an ordinary setup rather than a hypothetical one, with one of them refreshing)
    can observe a partially written file — valid up to wherever the writer had reached, then
    truncated — and see a corrupt-token `AuthError` for a credential that is actually fine one
    write later. The token is a bearer credential for an entire mailbox, so that race is worth
    closing here even though it was inherited rather than introduced by this port.

    The fix: write the new content to a temp file IN THE SAME DIRECTORY, harden it before any
    content lands in it (same rule as before — the restrictive mode has to be in place at
    creation, not fixed up afterward), then `os.replace()` it onto `token_path`. `os.replace` is
    a single filesystem rename — POSIX `rename(2)`, Windows `MoveFileEx` with
    `MOVEFILE_REPLACE_EXISTING` — both atomic, so a concurrent reader sees either the whole old
    file or the whole new one, never a partial write. "Same directory" is what keeps this a
    same-filesystem rename; some runtimes silently fall back to copy-then-delete across a mount
    boundary, which would reopen exactly the race being closed here.

    A silent change worth stating rather than leaving implicit: the OLD direct-write path
    passed `O_NOFOLLOW` to refuse writing through a symlink at `token_path` (see
    `_refuse_symlink`'s docstring for why POSIX still needed that as well). This path drops it,
    on purpose, because it is no longer the operation doing the writing. `mkstemp` creates a
    brand-new file under a random name with `O_EXCL`, so there is nothing at that name for a
    symlink to have been swapped in for; `os.replace` then retargets the directory entry at
    `token_path` atomically without ever dereferencing whatever is currently there, symlink or
    not. Both properties together are a STRICTLY SAFER guarantee than `O_NOFOLLOW` on a direct
    open ever was — that flag only refused a symlink it happened to see at open time, which
    was still racy by construction (see `_refuse_symlink`). `_refuse_symlink(token_path)` is
    still called just below, but now as an early, friendlier error for the common case, not as
    the mechanism the safety property depends on.
    """
    token_dir = os.path.dirname(token_path) or "."
    # "." is a relative-path sentinel meaning "current directory", not a credential.
    if token_dir != "." and not os.path.isdir(token_dir):  # nosec B105
        os.makedirs(token_dir, exist_ok=True)
        _harden(token_dir)              # only harden a dir we created; don't mutate a caller's (#4)
    _refuse_symlink(token_path)          # refuse to replace a pre-existing symlink at this name
    project = client_project or _stored_client_project(token_path)
    fd, tmp_path = tempfile.mkstemp(dir=token_dir, prefix=".token-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            _harden(tmp_path, fd)       # restrictive mode enforced before content is written
            payload = json.loads(creds.to_json())
            if project is not None:
                payload["client_project"] = project
            f.write(json.dumps(payload))
        os.replace(tmp_path, token_path)   # atomic swap; never a reader-visible partial write
    except BaseException:
        try:
            os.remove(tmp_path)          # the swap never happened; don't leave the temp behind
        except OSError:
            pass
        raise


# Where a client-secrets file comes from, said once. Every failure below ends with this,
# because "your file is wrong" without "and here is the file you should have" is half an error.
_WHERE_FROM = ("It must be the JSON for a Google Cloud OAuth client of type **Desktop app**. "
               "Download it from the Cloud console, or install the CSA one, then point "
               "CSA_GGC_CLIENT_SECRETS at it or place it at "
               "~/.csa_google_gmail_calendar/client_secret.json.")


def read_client_secrets(path: str) -> dict:
    """Parse an OAuth client-secrets file into a client config, or raise an actionable `AuthError`.

    This exists so that **we** open the file rather than `google_auth_oauthlib`, for two reasons
    that are worth keeping apart (#449).

    **Encoding.** `from_client_secrets_file` opens with no `encoding=` argument, so a UTF-8 BOM
    lands at char 0 and `json.load` refuses a file that is perfectly valid JSON. A BOM is legal
    and common on Windows - `Set-Content -Encoding utf8` emits one under Windows PowerShell 5.1
    though not under PowerShell 7 - so tolerating it belongs in the client, not in a rule about
    who may write the file. `utf-8-sig` strips a BOM when present and is a no-op when absent.

    **Actionability.** The upstream failure is `Expecting value: line 1 column 1 (char 0)` raised
    from inside a dependency, naming neither the path nor the fact that a client-secrets file was
    being read. That is unactionable even when the file genuinely IS malformed, which is the case
    that outlives the BOM. Every raise here names the path, says what the file is for, and keeps
    the underlying parse detail rather than swallowing it.

    Callers hand the result to `from_client_config`.
    """
    try:
        with open(os.path.expanduser(path), encoding="utf-8-sig") as f:
            config = json.load(f)
    except FileNotFoundError:
        raise AuthError(f"No OAuth client secrets at {path}. {_WHERE_FROM}") from None
    except OSError as e:
        raise AuthError(f"Could not read the OAuth client secrets at {path}: {e}") from None
    except json.JSONDecodeError as e:
        # `e` carries "line 1 column 1 (char 0)"; keep it - it is the only thing that
        # distinguishes a BOM-like problem at char 0 from a truncated file at char 4000.
        raise AuthError(f"The OAuth client secrets at {path} are not valid JSON: {e}. "
                        f"{_WHERE_FROM}") from None
    if not isinstance(config, dict) or not (config.get("installed") or config.get("web")):
        # Valid JSON, wrong document. Overwhelmingly a service-account key. Upstream's own
        # message ("Client secrets must be for a web or installed app") names no file, and when
        # two candidate files are on disk that is the whole question.
        top = ", ".join(sorted(config)) if isinstance(config, dict) else type(config).__name__
        raise AuthError(f"The JSON at {path} is not an OAuth client: it has no 'installed' or "
                        f"'web' key (found: {top}). {_WHERE_FROM}")
    return config


def _public_identity_fields(path: str) -> dict[str, str]:
    """Only the NON-SECRET identity fields of a client-secrets file: `client_id`, `project_id`.

    A separate read from `read_client_secrets`, deliberately, and the separation is the point.
    That function returns the whole client config because `from_client_config` needs it — and
    that config contains `client_secret`. Anything pulled out of it therefore flows, to a taint
    analyser, from an object holding a secret; CodeQL is field-insensitive here and flagged
    printing a `client_id` as "logs sensitive data (secret) as clear text" four times over.

    The analyser was not wrong about the structure, only about the field. The answer is to stop
    routing a label through the credential: this reads the file again and returns only the two
    values that are public by construction — a `client_id` appears in every consent URL, a
    `project_id` in every 403 Google returns — so the value that reaches a `print` never passed
    through the same object as the secret. Suppressing the alert would have left that true of
    the code and false of the record.
    """
    try:
        with open(os.path.expanduser(path), encoding="utf-8-sig") as handle:
            body = json.load(handle)
    except (OSError, ValueError):
        return {}
    node = body.get("installed") or body.get("web") or {}
    return {key: str(node[key]) for key in ("client_id", "project_id") if node.get(key)}


def client_project_id(path: str | None) -> str | None:
    """The Google Cloud `project_id` a client-secrets file belongs to, or `None`.

    Returns `None` - never raises - when `path` is falsy, the file is absent, unreadable, or
    not a valid OAuth client-secrets document. This is diagnostic information only, so a
    failure to read it must never break a call that would otherwise work: every caller uses
    this purely to LABEL a credential or a consent flow, not to gate one.

    It is not a secret. The same `project_id` is disclosed on every OAuth consent screen (as
    part of the app identity Google shows the user) and in the body of every 403 Google returns
    when that project lacks an API a call needs. Do not "harden" this into raising or redacting
    later on the theory that a project id looks sensitive - it is exactly as public as the
    consent screen and the error message that already carry it, and hiding it here only removes
    the one place this project shows which project a credential or a consent flow belongs to.
    That silence is what let a real incident go unnoticed: a live probe defaulted to a
    sibling server's OAuth client, consent succeeded against a real Google account, and the
    first API call then failed 403 because that project had no Gmail API enabled - nothing in
    the flow ever said which project was in use, even though the `client_id` presented right
    there in the same file was opaque and the `project_id` sitting beside it was not.
    """
    if not path:
        return None
    return _public_identity_fields(path).get("project_id")


def _one_try_fewer(tries: int) -> None:
    if tries <= 1:
        raise AuthError("the saved sign-in keeps changing, so it can't be used. Is another "
                        "program writing to it? Nothing was sent or changed.")


def load_credentials(client_secrets_path: str, token_path: str, required: list[str],
                     *, force: bool = False, _tries: int = 3) -> Credentials:
    """Interactive: reuse the cache, else open a browser for consent. Terminal use only.

    `force=True` ignores the cache and re-consents. It does not delete anything: the
    existing token is replaced only once a new one is in hand, so a cancelled or failed
    consent leaves the old credentials working.

    Do NOT call this from a stdio MCP server — `run_local_server()` prints the consent URL
    to stdout (the JSON-RPC channel) and blocks on the browser redirect. Servers call
    `load_cached_credentials` instead, which has no such branch.
    """
    token_path = os.path.expanduser(token_path)
    before = token_version(token_path)
    creds = None if force else _read_cached(token_path, required)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        _refresh(creds)
        if token_version(token_path) != before:     # as in `load_cached_credentials`
            _one_try_fewer(_tries)
            return load_credentials(client_secrets_path, token_path, required, _tries=_tries - 1)
    else:
        config = read_client_secrets(client_secrets_path)    # we open it; see read_client_secrets (#449)
        creds = InstalledAppFlow.from_client_config(config, required).run_local_server(port=0)
    # `client_project_id` re-reads `client_secrets_path`, tolerating exactly the same absent/
    # malformed cases `read_client_secrets` above would already have raised on - by this point
    # that file was necessarily readable if the consent branch ran, and irrelevant if the
    # refresh branch did, so recomputing it here rather than threading a value through is the
    # simpler of the two and costs one extra, cheap, local file read.
    _write_token(token_path, creds, client_project_id(client_secrets_path))
    return creds


def token_version(token_path: str) -> tuple[int, int, int] | None:
    """Something that changes whenever the stored sign-in does; None when there is none."""
    try:
        found = os.stat(token_path)
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size, found.st_ino


def load_cached_credentials(token_path: str, required: list[str], *,
                            _tries: int = 3) -> Credentials:
    """Non-interactive: usable credentials from the token cache, or `AuthError`.

    This function deliberately contains **no** `InstalledAppFlow` branch, so a caller that
    must never prompt — the stdio MCP server — cannot reach interactive consent even by
    mistake. That is a structural guarantee rather than a convention. Refreshing an expired
    token is pure HTTP with no stdout writes, so it stays on this path.

    No `client_secrets_path` argument is needed: `to_json()` persists client_id/client_secret/
    token_uri into the cache, so a cached token is self-sufficient for refresh.
    """
    token_path = os.path.expanduser(token_path)
    if not os.path.exists(token_path):
        raise AuthError("no cached credentials - nobody has signed in yet. " + SIGN_IN_AGAIN)
    before = token_version(token_path)
    # `_read_cached` raises `ScopesMissingError` (naming the scopes) rather than returning
    # None for a scope-short token, so a None here means only "nothing loadable".
    creds = _read_cached(token_path, required, explain_missing_scopes=True)
    if creds is None:  # pragma: no cover - see docstring below this line
        # Unreachable given `_read_cached`'s CURRENT body: with `explain_missing_scopes=True`
        # it either raises (missing scopes, absent path - and the path was just checked above)
        # or returns real `Credentials`, never `None`. Kept, not deleted, because `_read_cached`
        # is declared to return `Credentials | None` regardless of that flag - mypy cannot see
        # the flag-dependent narrowing, so removing this guard would need `creds.valid` below to
        # run against a value typed `Credentials | None` with nothing to prove it is not `None`.
        # A future change to `_read_cached` that reintroduces a bare `None` under this flag
        # would silently resurrect the exact "no token is indistinguishable from one scope
        # short" bug `ScopesMissingError` exists to prevent - this is the guard against that,
        # not a path this test suite can reach honestly (forcing it would mean mocking
        # `_read_cached` itself, which tests the mock, not this function).
        raise AuthError("no usable cached credentials. " + SIGN_IN_AGAIN)
    if creds.valid:
        return creds
    if creds.expired and creds.refresh_token:
        _refresh(creds)
        # Refreshing takes a network call. If somebody signed in or out meanwhile, their choice
        # stands: neither write the old account back nor act as it. What is left is the moment
        # between this check and the write, too short to be worth a lock between programs.
        if token_version(token_path) != before:
            _one_try_fewer(_tries)
            return load_cached_credentials(token_path, required, _tries=_tries - 1)
        _write_token(token_path, creds)
        return creds
    raise AuthError(
        "cached credentials are invalid and cannot be refreshed. " + SIGN_IN_AGAIN)


# An env var NAME and a file path below, neither a credential.
_TOKEN_PATH_ENV_VAR = "CSA_GGC_TOKEN_PATH"  # nosec B105
_DEFAULT_TOKEN_PATH = "~/.csa_google_gmail_calendar/token.json"  # nosec B105


def token_path_default() -> str:
    """Where the token cache lives when nothing overrides it.

    Reads CSA_GGC_TOKEN_PATH so an operator can relocate the cache (onto an encrypted volume,
    a mounted secrets directory) without a code change. The fallback mirrors the sibling
    project's per-package dotdir convention (`~/.csa_google_workspace/token.json`), so someone
    running both servers gets two separate token files rather than a name collision.
    """
    return os.path.expanduser(os.environ.get(_TOKEN_PATH_ENV_VAR) or _DEFAULT_TOKEN_PATH)
