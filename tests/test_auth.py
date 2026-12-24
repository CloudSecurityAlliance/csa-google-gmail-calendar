"""Offline coverage for the OAuth flow: scope derivation, cache reading, re-consent detection,
and token-file hardening. Everything here monkeypatches the Google objects and uses a real
tmp_path token file — no browser, no network. Patterned on the sibling project's
tests/test_auth.py + tests/test_auth_lifecycle.py (csa-google-workspace), adapted for a
capability set instead of a read_only flag.
"""
import json
import os
import re

import pytest

from csa_google_gmail_calendar import auth, policy, scopes
from csa_google_gmail_calendar.exceptions import AuthError

B = "https://www.googleapis.com/auth/"


# --- scopes_for: what each capability requests -------------------------------------------

def test_read_only_capabilities_request_read_only_scopes():
    got = set(auth.scopes_for(frozenset({policy.MAIL_READ, policy.CALENDAR_READ})))
    assert f"{B}gmail.readonly" in got and f"{B}calendar.events.readonly" in got
    assert f"{B}gmail.modify" not in got, "spec §4: request what the capabilities need, no more"


def test_enabling_send_adds_the_send_and_compose_scopes():
    """Fix round 2: MAIL_SEND also requests gmail.compose, because drafts.send (send_draft's
    real Google endpoint) does not accept gmail.send at all - only compose/modify/full access
    do. Both survive here since gmail.modify (which would otherwise collapse compose away)
    is not enabled in this capability set."""
    base = set(auth.scopes_for(frozenset({policy.MAIL_READ})))
    with_send = set(auth.scopes_for(frozenset({policy.MAIL_READ, policy.MAIL_SEND})))
    assert with_send - base == {f"{B}gmail.send", f"{B}gmail.compose"}


def test_mail_write_needs_modify_and_says_so_only_when_enabled():
    assert f"{B}gmail.modify" in auth.scopes_for(frozenset({policy.MAIL_WRITE}))
    assert f"{B}gmail.modify" not in auth.scopes_for(frozenset({policy.MAIL_READ}))


def test_full_mailbox_scope_is_never_requested_without_mail_delete():
    every_but_delete = frozenset(policy.ALL_CAPABILITIES) - {policy.MAIL_DELETE}
    assert "https://mail.google.com/" not in auth.scopes_for(every_but_delete)


def test_the_consent_screen_for_mail_read_and_calendar_read_offers_no_write_access():
    """Sanity check on what a real consent screen shows: MAIL_READ + CALENDAR_READ alone must
    produce exactly the read-only scope strings below, and nothing that could modify anything.
    calendar.calendars.readonly (fix round 2 - needed to authorise get_calendar at all) is a
    read scope like the other three, so it belongs here too."""
    got = set(auth.scopes_for(frozenset({policy.MAIL_READ, policy.CALENDAR_READ})))
    assert got == {
        f"{B}gmail.readonly",
        f"{B}calendar.events.readonly",
        f"{B}calendar.calendarlist.readonly",
        f"{B}calendar.calendars.readonly",
        f"{B}calendar.freebusy",
    }


def test_default_enabled_capabilities_never_request_the_bare_mailbox_scope():
    """DEFAULT_ENABLED excludes MAIL_DELETE and CALENDAR_DELETE; the consent screen a fresh
    install shows must therefore never carry the one scope that grants permanent destroy."""
    assert "https://mail.google.com/" not in auth.scopes_for(policy.DEFAULT_ENABLED)


def test_every_capability_scope_is_ranked_in_the_privilege_lattice():
    """Completeness, fail-closed: an unranked scope in _CAPABILITY_SCOPES could never be
    checked against scopes.narrowest()'s answer for the methods it gates (carry-forward-
    task-9.md), so a typo or a scope scopes.py has not been taught about must fail loudly
    here rather than silently requesting something this codebase cannot reason about."""
    for capability, capability_scopes in auth._CAPABILITY_SCOPES.items():
        for scope in capability_scopes:
            assert scope in scopes.RANK, f"{capability!r} requests unranked scope {scope!r}"
            assert scope not in scopes.UNRANKED


def test_unknown_capability_is_silently_ignored_by_scopes_for():
    # scopes_for uses .get(capability, ()); an unknown key contributes nothing rather than
    # raising, which matches _GATES-style fail-closed behaviour living in policy.py instead.
    assert auth.scopes_for(frozenset({"not-a-real-capability"})) == []


# --- Fix round 1, item 1: redundant scopes must be collapsed --------------------------------

def test_default_posture_collapses_subsumed_readonly_scopes():
    """gmail.modify subsumes gmail.readonly AND gmail.compose (MAIL_SEND's fix-round-2
    addition); calendar.events subsumes calendar.events.readonly. Requesting the dominated
    scopes too is the over-declaration spec §4 criticises the official servers for, done in
    miniature - none of them may appear on the consent screen the default posture shows."""
    assert auth.scopes_for(policy.DEFAULT_ENABLED) == [
        f"{B}calendar.calendarlist.readonly",
        f"{B}calendar.calendars.readonly",
        f"{B}calendar.events",
        f"{B}calendar.freebusy",
        f"{B}gmail.modify",
        f"{B}gmail.send",
    ]


def test_read_only_posture_has_nothing_to_collapse():
    """No write scope is present, so every read scope stays - the exact set from the two
    tests above, restated here as one assertion covering the whole list."""
    assert auth.scopes_for(frozenset({policy.MAIL_READ, policy.CALENDAR_READ})) == [
        f"{B}calendar.calendarlist.readonly",
        f"{B}calendar.calendars.readonly",
        f"{B}calendar.events.readonly",
        f"{B}calendar.freebusy",
        f"{B}gmail.readonly",
    ]


def test_everything_posture_exact_scope_list():
    """ALL_CAPABILITIES adds MAIL_DELETE (bare mail.google.com) and CALENDAR_DELETE (which
    contributes the same calendar.events already present via CALENDAR_WRITE, so nothing new).
    mail.google.com is Gmail's full-access scope - Google's own consent-screen text for it is
    "Read, compose, send, and permanently delete all your email from Gmail" - and strictly
    contains gmail.modify and gmail.send (and, transitively through modify, gmail.readonly and
    gmail.compose), so all four collapse away here."""
    assert auth.scopes_for(frozenset(policy.ALL_CAPABILITIES)) == [
        "https://mail.google.com/",
        f"{B}calendar.calendarlist.readonly",
        f"{B}calendar.calendars.readonly",
        f"{B}calendar.events",
        f"{B}calendar.freebusy",
    ]


def test_gmail_send_is_absent_from_the_everything_set():
    """The assertion that would fail if someone later decided mail.google.com should NOT
    dominate gmail.send: it must not appear beside the scope that already grants it. Also
    covers the two scopes mail.google.com dominates only TRANSITIVELY, through gmail.modify
    (gmail.readonly, gmail.compose) - the case fix round 2 item 5's order-independent closure
    exists to get right regardless of _SUBSUMES's dict order."""
    got = auth.scopes_for(frozenset(policy.ALL_CAPABILITIES))
    assert f"{B}gmail.send" not in got
    assert f"{B}gmail.modify" not in got
    assert f"{B}gmail.readonly" not in got
    assert f"{B}gmail.compose" not in got


def test_gmail_send_survives_a_naive_rank_only_collapse():
    """The case a rank-order-only collapse would break: gmail.send (RANK 3) sits BELOW
    gmail.modify (RANK 8) in scopes.RANK, but Google gives sending its own scope deliberately -
    gmail.modify does not include it. It must survive when both are requested together."""
    got = auth.scopes_for(frozenset({policy.MAIL_WRITE, policy.MAIL_SEND}))
    assert f"{B}gmail.send" in got
    assert f"{B}gmail.modify" in got


def test_calendar_freebusy_survives_alongside_calendar_events():
    """The Calendar analogue of the gmail.send case: calendar.freebusy (RANK 2) sits below
    calendar.events (RANK 11) but is not implied by it - free/busy is a distinct, narrower
    read than the full event body."""
    got = auth.scopes_for(frozenset({policy.CALENDAR_READ, policy.CALENDAR_WRITE}))
    assert f"{B}calendar.freebusy" in got
    assert f"{B}calendar.events" in got
    assert f"{B}calendar.events.readonly" not in got     # this one IS subsumed


def test_subsumes_table_is_internally_consistent_with_rank():
    for dominant, dominated in auth._SUBSUMES.items():
        assert dominant in scopes.RANK
        for d in dominated:
            assert d in scopes.RANK
            assert scopes.RANK[dominant] > scopes.RANK[d]


def test_collapse_closure_is_independent_of_subsumes_dict_order():
    """Fix round 2, item 5. The bug: `scopes_for` used to walk `_SUBSUMES.items()` and test
    "is the dominant scope STILL present" one entry at a time, so if mail.google.com's entry
    happened to run before gmail.modify's, it removed gmail.modify from the wanted set first -
    and gmail.modify's own entry then found its dominant scope already gone and skipped
    removing gmail.readonly, which should have been dropped too (mail.google.com dominates it
    TRANSITIVELY, through gmail.modify). Shuffling the table's insertion order must not change
    the closure `_close_subsumption` computes from it."""
    forward = auth._close_subsumption(auth._SUBSUMES)
    reversed_table = dict(reversed(list(auth._SUBSUMES.items())))
    assert auth._close_subsumption(reversed_table) == forward
    # And the transitive fact itself must actually be there, not just order-stable:
    assert f"{B}gmail.readonly" in forward["https://mail.google.com/"]
    assert f"{B}gmail.compose" in forward["https://mail.google.com/"]


def test_scopes_for_collapse_is_independent_of_subsumes_dict_order(monkeypatch):
    """The integration-level counterpart: patch in a shuffled _SUBSUMES/_IMPLIES and confirm
    scopes_for(ALL_CAPABILITIES) is unchanged - this is the exact scenario (mail.google.com +
    gmail.modify both present) the ordering bug required to manifest."""
    shuffled = dict(reversed(list(auth._SUBSUMES.items())))
    monkeypatch.setattr(auth, "_SUBSUMES", shuffled)
    monkeypatch.setattr(auth, "_IMPLIES", auth._close_subsumption(shuffled))
    assert auth.scopes_for(frozenset(policy.ALL_CAPABILITIES)) == [
        "https://mail.google.com/",
        f"{B}calendar.calendarlist.readonly",
        f"{B}calendar.calendars.readonly",
        f"{B}calendar.events",
        f"{B}calendar.freebusy",
    ]


# --- needs_reconsent -----------------------------------------------------------------------

def test_a_granted_write_scope_satisfies_a_required_read_scope():
    assert not auth.needs_reconsent([f"{B}gmail.modify"], [f"{B}gmail.readonly"])


def test_a_missing_scope_needs_reconsent():
    assert auth.needs_reconsent([f"{B}gmail.readonly"], [f"{B}gmail.send"])


def test_needs_reconsent_false_when_granted_equals_required():
    """A trivial, identity-only check - true of ANY correct implementation, but also true of
    a bare `return False`, so it proves nothing about the subsumption logic on its own. The
    real coverage for that logic is the two parametrized tests below; this one stays as a
    basic sanity check that a fully-granted set is never told to re-consent."""
    required = auth.scopes_for(policy.DEFAULT_ENABLED)
    assert auth.needs_reconsent(granted=required, required=required) is False


# Fix round 2, items 1/2 (Critical): needs_reconsent's RANK-based mechanism failed OPEN - it
# answered "satisfied" for a granted/required pair where the granted scope does not actually
# grant the required one, on a whole-mailbox bearer-credential sufficiency check. These four
# pairs are exactly what proved it: each ranks the granted scope higher than the required one
# in scopes.RANK, without the granted scope actually including the required one.
_RANK_ONLY_WOULD_WRONGLY_SATISFY = [
    pytest.param(f"{B}gmail.modify", f"{B}gmail.send", id="modify-does-not-imply-send"),
    pytest.param(f"{B}calendar.events", f"{B}calendar.freebusy",
                id="events-does-not-imply-freebusy"),
    pytest.param(f"{B}calendar.events", f"{B}calendar.calendarlist.readonly",
                id="events-does-not-imply-calendarlist"),
    pytest.param(f"{B}gmail.settings.basic", f"{B}gmail.readonly",
                id="settings-basic-does-not-imply-readonly"),
]


@pytest.mark.parametrize("granted_scope,required_scope", _RANK_ONLY_WOULD_WRONGLY_SATISFY)
def test_needs_reconsent_true_for_pairs_a_rank_only_check_would_wrongly_satisfy(
        granted_scope, required_scope):
    """The orientation that exposes the bug: swap the granted/required scopes from
    test_a_missing_scope_needs_reconsent (which happens to land on the one orientation - lower
    rank granted, higher rank required - where a broken rank>= check gives the right answer by
    accident) and it must still say re-consent is needed."""
    assert auth.needs_reconsent([granted_scope], [required_scope]) is True


_GENUINE_IMPLICATIONS = [
    pytest.param(f"{B}gmail.modify", f"{B}gmail.readonly", id="modify-implies-readonly"),
    pytest.param(f"{B}gmail.modify", f"{B}gmail.compose", id="modify-implies-compose"),
    pytest.param(f"{B}calendar.events", f"{B}calendar.events.readonly",
                id="events-implies-events-readonly"),
    pytest.param("https://mail.google.com/", f"{B}gmail.modify", id="full-implies-modify"),
    pytest.param("https://mail.google.com/", f"{B}gmail.send", id="full-implies-send"),
    pytest.param("https://mail.google.com/", f"{B}gmail.readonly",
                id="full-implies-readonly-transitively-through-modify"),
]


@pytest.mark.parametrize("granted_scope,required_scope", _GENUINE_IMPLICATIONS)
def test_needs_reconsent_false_for_genuine_implications(granted_scope, required_scope):
    assert auth.needs_reconsent([granted_scope], [required_scope]) is False


# --- _read_cached / load_cached_credentials: error shape --------------------------------

def test_scope_short_token_raises_its_own_type_not_a_generic_auth_error(tmp_path):
    """REVIEW FOCUS #4. 'Your login is fine but one scope short' is a different instruction
    from 'you have not logged in', and the remedy reads differently even though the command
    is the same."""
    import json
    tok = tmp_path / "token.json"
    tok.write_text(json.dumps({"token": "x", "refresh_token": "y", "client_id": "c",
                               "client_secret": "s", "scopes": [f"{B}gmail.readonly"]}))
    with pytest.raises(auth.ScopesMissingError) as ei:
        auth.load_cached_credentials(str(tok), [f"{B}gmail.readonly", f"{B}gmail.send"])
    assert ei.value.scopes == [f"{B}gmail.send"]
    assert "re-consent" in str(ei.value)


def test_an_absent_token_is_a_plain_auth_error_not_a_scope_error(tmp_path):
    with pytest.raises(AuthError) as ei:
        auth.load_cached_credentials(str(tmp_path / "nope.json"), [f"{B}gmail.readonly"])
    assert not isinstance(ei.value, auth.ScopesMissingError)


def test_a_valid_unexpired_cached_token_is_returned_without_refreshing(tmp_path):
    """The plain happy path: a token with a real, future `expiry` is not expired at all, so
    `load_cached_credentials` must return it directly - neither raising nor refreshing."""
    import json
    tok = tmp_path / "token.json"
    tok.write_text(json.dumps({"token": "x", "refresh_token": "y", "client_id": "c",
                               "client_secret": "s", "token_uri": "https://oauth2.googleapis.com/token",
                               "expiry": "2999-01-01T00:00:00Z",
                               "scopes": [f"{B}gmail.readonly"]}))
    result = auth.load_cached_credentials(str(tok), [f"{B}gmail.readonly"])
    assert result.valid is True
    assert result.token == "x"


def test_a_corrupt_token_file_does_not_echo_its_contents(tmp_path):
    """Never interpolate the cause — it may carry token material."""
    tok = tmp_path / "token.json"
    tok.write_text("{not json")
    with pytest.raises(AuthError) as ei:
        auth.load_cached_credentials(str(tok), [f"{B}gmail.readonly"])
    assert "not json" not in str(ei.value)
    assert ei.value.__cause__ is not None          # preserved via `from e`, just not interpolated


# --- lifecycle: cache / refresh / consent, with fakes standing in for google-auth --------

class FakeCreds:
    def __init__(self, *, valid=True, expired=False, refresh_token="rt", scopes=None):
        self.valid = valid
        self.expired = expired
        self.refresh_token = refresh_token
        self.scopes = auth.scopes_for(policy.DEFAULT_ENABLED) if scopes is None else scopes
        self.refreshed = False

    def refresh(self, request):
        self.refreshed = True
        self.valid = True

    def to_json(self):
        return '{"token": "fake"}'


class RaisingCreds:
    """Refresh that fails the way a revoked refresh token fails: GoogleAuthError from Google,
    not a local bug."""
    valid = False
    expired = True
    refresh_token = "rt"

    def __init__(self, scopes=None):
        self.scopes = auth.scopes_for(policy.DEFAULT_ENABLED) if scopes is None else scopes

    def refresh(self, request):
        from google.auth.exceptions import RefreshError
        raise RefreshError("invalid_grant: Token has been expired or revoked.")


class FakeFlow:
    def __init__(self, creds):
        self.creds = creds

    def run_local_server(self, port=0):
        return self.creds


def _no_flow(*args, **kwargs):
    raise AssertionError("the interactive OAuth flow should not run on this path")


def _patch_from_file(monkeypatch, creds_or_exc):
    def loader(path, *a, **k):
        if isinstance(creds_or_exc, Exception):
            raise creds_or_exc
        return creds_or_exc
    monkeypatch.setattr(auth.Credentials, "from_authorized_user_file", loader)


def _patch_flow(monkeypatch, creds):
    monkeypatch.setattr(auth.InstalledAppFlow, "from_client_config",
                        lambda config, scopes: FakeFlow(creds))


def _client_secrets(tmp_path):
    p = tmp_path / "client_secret.json"
    p.write_text('{"installed":{"client_id":"cid","client_secret":"cs",'
                 '"auth_uri":"https://accounts.google.com/o/oauth2/auth",'
                 '"token_uri":"https://oauth2.googleapis.com/token"}}', encoding="utf-8")
    return str(p)


def _required(tmp_path=None):
    return auth.scopes_for(policy.DEFAULT_ENABLED)


def test_valid_cached_token_is_returned_without_flow(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text("{}")
    cached = FakeCreds(valid=True)
    _patch_from_file(monkeypatch, cached)
    monkeypatch.setattr(auth.InstalledAppFlow, "from_client_config", _no_flow)

    assert auth.load_credentials("client.json", str(token), _required()) is cached


def test_missing_token_triggers_oauth_flow(tmp_path, monkeypatch):
    token = tmp_path / "sub" / "token.json"   # neither file nor dir exists yet
    fresh = FakeCreds(valid=True)
    _patch_flow(monkeypatch, fresh)

    result = auth.load_credentials(_client_secrets(tmp_path), str(token), _required())
    assert result is fresh and token.exists()


def test_cached_expired_token_is_refreshed_and_persisted(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text("{}")
    creds = FakeCreds(valid=False, expired=True, refresh_token="rt")
    _patch_from_file(monkeypatch, creds)
    monkeypatch.setattr(auth, "Request", lambda: None)
    monkeypatch.setattr(auth.InstalledAppFlow, "from_client_config", _no_flow)

    result = auth.load_cached_credentials(str(token), _required())
    assert result is creds and creds.refreshed is True
    assert token.read_text(encoding="utf-8") == '{"token": "fake"}'          # refreshed token persisted


def test_cached_unrefreshable_token_raises(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text("{}")
    _patch_from_file(monkeypatch, FakeCreds(valid=False, expired=False, refresh_token=None))
    monkeypatch.setattr(auth.InstalledAppFlow, "from_client_config", _no_flow)

    with pytest.raises(AuthError):
        auth.load_cached_credentials(str(token), _required())


def test_revoked_refresh_token_surfaces_as_auth_error_not_a_raw_google_exception(tmp_path, monkeypatch):
    """A refresh token can be revoked server-side (user revoked app access, admin action,
    password change). `_refresh` must translate the resulting GoogleAuthError into this
    package's own AuthError rather than letting google-auth's exception cross the boundary,
    so a caller can catch one exception type regardless of why auth failed."""
    token = tmp_path / "token.json"
    token.write_text("{}")
    _patch_from_file(monkeypatch, RaisingCreds())
    monkeypatch.setattr(auth, "Request", lambda: None)
    monkeypatch.setattr(auth.InstalledAppFlow, "from_client_config", _no_flow)

    with pytest.raises(AuthError) as ei:
        auth.load_cached_credentials(str(token), _required())
    assert not isinstance(ei.value, auth.ScopesMissingError)
    assert ei.value.__cause__ is not None
    from google.auth.exceptions import GoogleAuthError
    assert not isinstance(ei.value, GoogleAuthError)


def test_refresh_failure_tells_the_user_to_re_authenticate(tmp_path, monkeypatch):
    """Fix round 1, item 3. 'could not refresh' alone leaves the caller with no next step, and
    the remedy is always the same regardless of why Google refused - name it, without ever
    interpolating the underlying exception (which may carry an echoed request body)."""
    token = tmp_path / "token.json"
    token.write_text("{}")
    revoked_message = "invalid_grant: Token has been expired or revoked."
    _patch_from_file(monkeypatch, RaisingCreds())
    monkeypatch.setattr(auth, "Request", lambda: None)
    monkeypatch.setattr(auth.InstalledAppFlow, "from_client_config", _no_flow)

    with pytest.raises(AuthError, match="`authenticate` tool, or run `csa-google-gmail-calendar login") as ei:
        auth.load_cached_credentials(str(token), _required())
    assert revoked_message not in str(ei.value)      # cause not interpolated into the message
    assert ei.value.__cause__ is not None            # but preserved via `from e`


def test_insufficient_scopes_forces_reconsent_on_the_interactive_path(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text("{}")
    stale = FakeCreds(valid=True, scopes=[s for s in _required() if "send" not in s])
    _patch_from_file(monkeypatch, stale)
    fresh = FakeCreds(valid=True)
    _patch_flow(monkeypatch, fresh)

    assert auth.load_credentials(_client_secrets(tmp_path), str(token), _required()) is fresh


def test_load_credentials_refreshes_an_expired_cached_token_without_running_the_flow(
        tmp_path, monkeypatch):
    """`load_credentials` has its own expired-and-refreshable branch, separate from
    `load_cached_credentials`'s - it must refresh in place and persist the result rather than
    falling through to the interactive browser flow."""
    token = tmp_path / "token.json"
    token.write_text("{}")
    cached = FakeCreds(valid=False, expired=True, refresh_token="rt")
    _patch_from_file(monkeypatch, cached)
    monkeypatch.setattr(auth, "Request", lambda: None)
    monkeypatch.setattr(auth.InstalledAppFlow, "from_client_config", _no_flow)

    result = auth.load_credentials(_client_secrets(tmp_path), str(token), _required())

    assert result is cached and cached.refreshed is True
    assert token.read_text(encoding="utf-8") == '{"token": "fake"}'          # refreshed token persisted


# --- token-file hardening -------------------------------------------------------------------

def test_file_is_owner_only_is_none_for_a_path_that_does_not_exist(tmp_path):
    """Unknown, not False - a missing file is not "readable by others", and reporting it as
    such would tighten permissions on nothing. Platform-independent: this is the check before
    the POSIX/Windows branch, common to both."""
    assert auth.file_is_owner_only(str(tmp_path / "no-such-file.json")) is None


def test_written_token_and_dir_are_owner_only(tmp_path, monkeypatch):
    token = tmp_path / "creds" / "token.json"   # dir is created by load_credentials
    _patch_flow(monkeypatch, FakeCreds(valid=True))

    auth.load_credentials(_client_secrets(tmp_path), str(token), _required())

    assert auth.file_is_owner_only(str(token)) is True
    assert auth.file_is_owner_only(str(token.parent)) is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits; Windows path covered separately")
def test_a_preexisting_looser_mode_is_hardened_before_content_is_written(tmp_path):
    """A file created 0644 and chmod'd to 0600 afterwards is world-readable for the moment in
    between. Under the atomic-replace design (fix round 1, item 2) the mode of the OLD file at
    `token_path` is irrelevant: the new content is written into a freshly created, separately
    hardened temp file, and only a completed, correctly-permissioned file is ever swapped onto
    `token_path` via `os.replace`. So the final file is 0600 not because something chmod'd the
    old one, but because the replacement was born correctly-permissioned."""
    token = tmp_path / "token.json"
    token.write_text("old-content-that-must-not-survive")
    token.chmod(0o644)                                     # pre-existing, world-readable

    auth._write_token(str(token), FakeCreds(valid=True))

    assert auth.file_is_owner_only(str(token)) is True
    assert token.read_text(encoding="utf-8") == '{"token": "fake"}'


# --- Fix round 1, item 2: the write must be atomic (temp file + os.replace) -----------------

def test_write_token_leaves_no_temp_file_behind_on_success(tmp_path):
    token = tmp_path / "token.json"
    token.write_text("old")
    auth._write_token(str(token), FakeCreds(valid=True))
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".token-")]
    assert leftovers == []
    assert token.read_text(encoding="utf-8") == '{"token": "fake"}'


def test_write_token_temp_file_is_created_in_the_same_directory(tmp_path, monkeypatch):
    """os.replace is only atomic within one filesystem; mkstemp must be given `dir=` rather
    than falling back to the system temp directory, or the replace could cross a mount
    boundary and silently degrade to copy-then-delete."""
    token = tmp_path / "sub" / "token.json"
    seen_dirs = []
    real_mkstemp = auth.tempfile.mkstemp

    def spy(*args, **kwargs):
        seen_dirs.append(kwargs.get("dir"))
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(auth.tempfile, "mkstemp", spy)
    auth._write_token(str(token), FakeCreds(valid=True))
    assert seen_dirs == [str(token.parent)]


class _ExplodingCreds:
    def to_json(self):
        raise RuntimeError("boom mid-write")


def test_a_failed_write_leaves_the_previous_token_file_untouched(tmp_path):
    """The whole point of atomic replace: a writer that dies partway through must never
    truncate the real file. The old, valid content survives until a complete replacement is
    ready to swap in - and the abandoned temp file is cleaned up, not left behind."""
    token = tmp_path / "token.json"
    token.write_text("old-good-token")

    with pytest.raises(RuntimeError):
        auth._write_token(str(token), _ExplodingCreds())

    assert token.read_text(encoding="utf-8") == "old-good-token"          # untouched, not truncated
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".token-")]
    assert leftovers == []                                 # temp file cleaned up on failure


def test_a_failed_write_whose_cleanup_also_fails_still_raises_the_original_error(
        tmp_path, monkeypatch):
    """The cleanup `os.remove(tmp_path)` inside the `except BaseException` handler can itself
    fail (the temp file already gone, a permission error) - that must not mask or replace the
    ORIGINAL failure that triggered cleanup in the first place; it is swallowed
    (`except OSError: pass`), and the write's own exception still propagates."""
    token = tmp_path / "token.json"
    token.write_text("old-good-token")
    monkeypatch.setattr(auth.os, "remove",
                        lambda path: (_ for _ in ()).throw(OSError("temp file already gone")))

    with pytest.raises(RuntimeError, match="boom mid-write"):
        auth._write_token(str(token), _ExplodingCreds())

    assert token.read_text(encoding="utf-8") == "old-good-token"          # still untouched


def test_symlinked_token_path_is_refused(tmp_path):
    link = tmp_path / "token.json"
    try:
        link.symlink_to(tmp_path / "nonexistent-target.json")  # dangling -> reaches the write
    except (OSError, NotImplementedError):
        pytest.skip("this platform will not create a symlink without elevation")
    with pytest.raises(OSError):
        auth._write_token(str(link), FakeCreds(valid=True))


def test_preexisting_token_dir_is_not_mutated_as_a_side_effect(tmp_path):
    d = tmp_path / "caller-dir"
    d.mkdir()
    if os.name != "nt":
        d.chmod(0o755)
    before = auth.file_is_owner_only(str(d))
    token = d / "token.json"

    auth._write_token(str(token), FakeCreds(valid=True))

    assert auth.file_is_owner_only(str(d)) == before        # unchanged, not hardened for them
    assert auth.file_is_owner_only(str(token)) is True       # the file we created IS hardened


# --- token_path_default ----------------------------------------------------------------------

def test_token_path_default_expands_home_when_env_var_is_unset(monkeypatch):
    """Named and written to be true regardless of the actual environment this test runs in:
    without the delenv, anyone with CSA_GGC_TOKEN_PATH set in their own shell would see this
    test fail on an assertion the test's own name claims doesn't apply to them."""
    monkeypatch.delenv("CSA_GGC_TOKEN_PATH", raising=False)
    path = auth.token_path_default()
    assert path == os.path.expanduser("~/.csa_google_gmail_calendar/token.json")
    assert not path.startswith("~")


def test_token_path_default_honours_its_env_var(monkeypatch, tmp_path):
    override = str(tmp_path / "elsewhere" / "token.json")
    monkeypatch.setenv("CSA_GGC_TOKEN_PATH", override)
    assert auth.token_path_default() == override


# --- read_client_secrets ---------------------------------------------------------------------

def test_missing_client_secrets_names_the_path_and_the_env_var(tmp_path):
    with pytest.raises(AuthError, match="CSA_GGC_CLIENT_SECRETS"):
        auth.read_client_secrets(str(tmp_path / "nope.json"))


def test_client_secrets_that_is_not_json_names_the_path(tmp_path):
    bad = tmp_path / "client_secret.json"
    bad.write_text("{not json")
    with pytest.raises(AuthError, match=re.escape(str(bad))):
        auth.read_client_secrets(str(bad))


def test_client_secrets_unreadable_for_a_reason_other_than_missing_names_the_path(tmp_path):
    """`FileNotFoundError` gets its own message (tested above); every other `OSError` - a
    directory where a file was expected, a permission error - is a different failure and gets
    a different message, but must still be an `AuthError` naming the path, not a bare OSError
    escaping from inside this function."""
    a_directory = tmp_path / "client_secret.json"
    a_directory.mkdir()          # open() on a directory raises IsADirectoryError, an OSError
    with pytest.raises(AuthError, match=f"Could not read.*{re.escape(str(a_directory))}"):
        auth.read_client_secrets(str(a_directory))


def test_client_secrets_missing_installed_or_web_key_is_refused(tmp_path):
    # The shape of a service-account key, not an installed-app OAuth client.
    bad = tmp_path / "client_secret.json"
    bad.write_text('{"type": "service_account", "project_id": "x"}')
    with pytest.raises(AuthError, match="installed"):
        auth.read_client_secrets(str(bad))


# --- client_project_id -----------------------------------------------------------------------

def test_client_project_id_reads_the_installed_project_id(tmp_path):
    p = tmp_path / "client_secret.json"
    p.write_text('{"installed":{"client_id":"cid","project_id":"my-fake-project-123"}}')
    assert auth.client_project_id(str(p)) == "my-fake-project-123"


def test_client_project_id_reads_the_web_project_id(tmp_path):
    p = tmp_path / "client_secret.json"
    p.write_text('{"web":{"client_id":"cid","project_id":"other-fake-project-456"}}')
    assert auth.client_project_id(str(p)) == "other-fake-project-456"


def test_client_project_id_is_none_for_a_missing_file(tmp_path):
    assert auth.client_project_id(str(tmp_path / "nope.json")) is None


def test_client_project_id_is_none_for_malformed_json(tmp_path):
    p = tmp_path / "client_secret.json"
    p.write_text("{not json")
    assert auth.client_project_id(str(p)) is None


def test_client_project_id_is_none_for_a_service_account_key(tmp_path):
    # No 'installed' or 'web' key - the same document `read_client_secrets` refuses.
    p = tmp_path / "client_secret.json"
    p.write_text('{"type": "service_account"}')
    assert auth.client_project_id(str(p)) is None


def test_client_project_id_is_none_when_the_client_has_no_project_id(tmp_path):
    p = tmp_path / "client_secret.json"
    p.write_text('{"installed":{"client_id":"cid"}}')
    assert auth.client_project_id(str(p)) is None


def test_client_project_id_is_none_for_a_falsy_path():
    assert auth.client_project_id(None) is None
    assert auth.client_project_id("") is None


def test_client_project_id_never_raises_for_an_unreadable_directory(tmp_path):
    # A directory where a file was expected - the same OSError-shaped edge `read_client_secrets`
    # itself is not specifically tested against, but `client_project_id` must swallow regardless.
    d = tmp_path / "a_directory_not_a_file.json"
    d.mkdir()
    assert auth.client_project_id(str(d)) is None


# --- token.json records its own project (auth.py's `_write_token` / `_stored_client_project`) -

def test_write_token_records_the_client_project_when_given_one(tmp_path):
    token = tmp_path / "token.json"
    auth._write_token(str(token), FakeCreds(valid=True), "my-fake-project-123")
    written = json.loads(token.read_text(encoding="utf-8"))
    assert written["client_project"] == "my-fake-project-123"


def test_write_token_omits_client_project_when_none_is_known(tmp_path):
    token = tmp_path / "token.json"
    auth._write_token(str(token), FakeCreds(valid=True))
    written = json.loads(token.read_text(encoding="utf-8"))
    assert "client_project" not in written


def test_write_token_preserves_a_previously_recorded_project_across_a_refresh_rewrite(tmp_path):
    """`Credentials.to_json()` only serialises the fields the `Credentials` class itself knows
    about, so a caller that rewrites a token without a project id in hand (the refresh path in
    `load_cached_credentials`, which never reads the client-secrets file) must not silently
    erase a project id an earlier write recorded."""
    token = tmp_path / "token.json"
    token.write_text('{"token": "old", "client_project": "my-fake-project-123"}')
    auth._write_token(str(token), FakeCreds(valid=True))          # no client_project passed
    written = json.loads(token.read_text(encoding="utf-8"))
    assert written["client_project"] == "my-fake-project-123"


def test_write_token_an_explicit_client_project_overrides_the_stored_one(tmp_path):
    token = tmp_path / "token.json"
    token.write_text('{"token": "old", "client_project": "stale-fake-project"}')
    auth._write_token(str(token), FakeCreds(valid=True), "fresh-fake-project")
    written = json.loads(token.read_text(encoding="utf-8"))
    assert written["client_project"] == "fresh-fake-project"


def test_load_credentials_records_the_client_project_on_first_consent(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    secrets = tmp_path / "client_secret.json"
    secrets.write_text(
        '{"installed":{"client_id":"cid","client_secret":"cs",'
        '"auth_uri":"https://accounts.google.com/o/oauth2/auth",'
        '"token_uri":"https://oauth2.googleapis.com/token",'
        '"project_id":"my-fake-project-123"}}')
    _patch_flow(monkeypatch, FakeCreds(valid=True))

    auth.load_credentials(str(secrets), str(token), _required())

    written = json.loads(token.read_text(encoding="utf-8"))
    assert written["client_project"] == "my-fake-project-123"
