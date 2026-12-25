# Changelog

All notable changes to this project are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.6.0] - 2026-12-24

Nobody has to sign in again. The packaged server was run against a real Google account on 2026-12-24: reading, drafts,
replies, sending, labels, trash, saved attachments and calendar events. **Not tried there:** answering an invitation,
inviting guests, marking spam, and signing in or out. Those are tested against Google's published description of
the API, or not with Google at all.

### Added
- **A weekly check of Google's published API documents** (#58): `scripts/api_review.py` and
  `.github/workflows/api-review.yml` compare `specs/` with the live documents and release notes, and keep one
  issue open while there is something to review.
- **`draft_reply`: answer a message as an unsent draft** (#48), inside its conversation and with the same
  recipients as `reply` or `reply_all`. Editing a reply draft now keeps it in the conversation.
- **`get_message` says whether the domain in From really sent the message** (#57): the SPF, DKIM and DMARC results Google
  recorded, a verdict with the reason, and warnings such as replies going to an unrelated domain. A result the
  sender could have written is never used. `include_headers=true` returns every header.
- **[Setup guide](docs/setup.md)** for Claude, Codex and Antigravity (#47).
- **`set_event_reminders` and `set_event_availability`** (#35), and `reminders` and `show_as` on `create_event`.
  Nobody is notified, and only that part of the event changes.
- **`search_messages(include_headers=true)`** (#56): date, sender, to, cc and subject for each message, with no
  body text.
- **`get_draft` returns bcc, the attachment list and, with `full_body=true`, the whole text.**

### Fixed
- **Drafts showed as blank** (#49). Google returns a draft already parsed, and the server looked for the raw
  form. `list_drafts` now fetches each draft's headers, which Google leaves out of the list.
- **`list_events` gave a repeating event the date its series began** (#55). With both `time_min` and
  `time_max` it now returns each repeat inside the window, in order. `expand_recurring` overrides this.
- **`list_history` could skip changes** (#63). It returned the first page with Google's newest `history_id`, so
  a caller who saved that id never saw the rest. It now says when there is more, takes `page_token`, and keeps
  `history_id` at the start until the last page.
- **`list_calendars` returned only the first 100 calendars.** It now reads every page (#63).
- **A failed send said "a retry may succeed"** (#63), which could email people twice. After a server error or a
  lost connection the server now says the change may have been made, and to look first.
- **One send could go out twice, with nobody told** (#63). The network library repeats any request whose
  connection closes before an answer arrives. Changes are now sent once.
- **Replies go to the `Reply-To` address when a message you received has one**, as in other mail programs. `get_message` now
  returns it. `reply_all` also works when only copied people are left to answer.
- **An attached email's text could be shown as the message's own text.**
- **Lost connections and expired sign-ins had no explanation**, only "Error executing tool" (#63). Rate limits
  that Google reports as "403" no longer read as a permission problem.
- **Signing in again, or as another account, takes effect at once** instead of after a restart (#63).
- **Sign-in messages name something you can do** (#54): the `authenticate` tool, or the `login` command.
- **Replies carry the whole chain of `References`**, so other mail programs keep the conversation together.
- **More hidden characters are made visible** (#63): invisible tag characters, a second set of control codes,
  and a bare carriage return.
- **A reply to a message you sent goes to the people in its To** (#71), as in Gmail. It went to you.
  `reply_all` adds Cc; Bcc is never included. Mail a web form sends from you to you is answered to its `Reply-To`.
- **`reply_all` leaves out your own `you+something@` address** (#71).
- **`create_label` sends the two visibility settings Google marks as required.**
- **`report_a_problem` no longer fails when PyPI's answer is cut off** (#63).

### Changed
- **Tools that must read first are offered only when reading is allowed.** `reply`, `reply_all`, `forward` and
  `reschedule_event` used to be listed without that permission and always refused.
- **`list_drafts` returns Google's short snippet** instead of the start of the body.
- **`send_updates` accepts only Google's three values**: `all`, `externalOnly` and `none`.
- **Needs `google-api-python-client` 2.100 or later** (#44): older ones can't be imported on Python 3.14. `oauthlib` 5
  and `mcp` 3 are not accepted until they have been tried.
- **The server tells the AI what a `␛` or `�` in a result means** (#14): a hidden character was there.
- **The API snapshots are current as of 2026-12-22** (#58). No method was added or removed. Google added 13
  narrower permissions; this server knows about them and does not ask for them yet, so nobody has to consent
  again.
- **The README and the package summary say this project is not affiliated with or endorsed
  by Google.** The name carries Google's, so the README now states that near the top, with a
  trademark notice, and the PyPI summary ends with it. Documentation and package metadata
  only: no code, tool or behaviour changed.

## [0.5.1] - 2026-09-29
### Fixed
- **Two path guards were dead on Windows, each for a different reason, and both are
  now version- and platform-proof.**

  `DownloadPolicy.resolve` promises an absolute filename - a value taken from
  whichever attachment part of a message a stranger wrote - is *"refused outright
  rather than silently reinterpreted"*. It was not. `WindowsPath("/etc/passwd")
  .is_absolute()` is `False` because pathlib wants a drive letter, so the guard fell
  through and `root / Path("/etc/passwd")` evaluated to `C:\etc\passwd` - the join
  discarding the root. Repaired with `os.path.isabs`, which then **broke again on
  3.14**: Python 3.13 changed `ntpath.isabs` to require a drive letter too. Now
  `_is_rooted()`, which tests for a leading separator directly. Measured `True` on
  3.12 and 3.14 alike.

  The embedded-NUL refusal had the same shape. It relied on `Path.resolve()` raising
  `ValueError`, which 3.14 no longer does - so the refusal silently became "does not
  exist". Now `_refuse_nul()`, an explicit check.

  **Nothing escaped in either case** - the containment check on the resolved path
  refused these inputs throughout. Both were first-of-two layers that existed and
  did not run.

- `Path.read_text()` used the locale encoding, which is cp1252 on Windows, and died
  on a non-Latin-1 byte in this package's own source. All 25 call sites now pass
  `encoding="utf-8"`.

- A filesystem path handed to `pytest.raises(match=...)` is a regex, and a Windows
  path begins `C:\Users` - `\U` is an incomplete escape, so the pattern failed to
  compile before the assertion ran.

### Changed
- **The outgoing-attachment directory default moved to `~/CSA-Uploads`**, from
  `~/Documents/CSA-Outbox`. On Windows the old default was wrong in a way nothing
  reported: OneDrive's Known Folder Move redirects Documents by default,
  `os.path.expanduser` string-joins `$HOME/Documents` regardless, and both paths
  exist - so somebody told to create the outbox created it in the Documents they
  could see while the server read one they could not.

  **If you have files in `~/Documents/CSA-Outbox`, move them to `~/CSA-Uploads`.**
  Nothing migrates them: the server still never creates or moves this directory,
  because its existence is what turns attaching on.

- A required `windows-latest` CI job now runs the suite on every pull request. Every
  job before it was ubuntu, which is why the defects above went unobserved.
### Changed
- **Requires Python 3.14 or later** (`requires-python = ">=3.14"`, was `>=3.10`).

  **This is breaking for anyone installing on 3.10-3.13, despite the patch version
  number.** It is a policy choice rather than a technical one - the code runs on
  3.10 - recorded as [DEC-025][dec025] with its costs and the rejected alternative
  written down. The version number is a patch because nothing about the tool
  surface changed; the installability change is called out here instead of being
  implied by a digit.

[dec025]: https://github.com/CloudSecurityAlliance-Internal/CINO-Platform-Engineering/blob/main/DECISIONS.md

### Changed
- **The uploads directory default moved to `~/CSA-Uploads`**, from
  `~/Documents/CSA-Outbox`. On Windows the old default was wrong in a way nothing
  reported: OneDrive's Known Folder Move redirects Documents by default,
  `os.path.expanduser` string-joins `$HOME/Documents` regardless, and both paths
  exist — so somebody told to create the outbox created it in the Documents they
  could see, while the server read one they could not, and attaching stayed off.

  The new location sits beside `~/Downloads` rather than inside it — inside is the
  configuration `check_directories_disjoint` refuses — and under a home root that
  nothing redirects on any platform.

  **If you have files in `~/Documents/CSA-Outbox`, move them to `~/CSA-Uploads`.**
  Nothing migrates them: the server still never creates or moves this directory,
  because its existence is what turns attaching on. If attaching goes quiet after
  this upgrade, that is why, and the startup message names the new path.

## [0.5.0] - 2026-09-28

### Added
- **`report_a_problem` says whether you are out of date, and how you installed.** It
  reported the installed version and never asked whether that version was current, so a
  careful bug report could be written in detail against something fixed three releases ago —
  the reporter's time first, the maintainer's second.

  The report now carries the version with `(latest)` / `** OUT OF DATE — PyPI has X **` /
  `(could not check PyPI)`, the **install route**, and the exact upgrade command for *that*
  route — `pipx upgrade`, `uv tool upgrade`, `pip install --upgrade`, or `git pull` for a
  working tree, where telling somebody to install over their own checkout would be wrong
  advice and possibly destructive. The same fields are in the structured payload, so a
  caller can act on them rather than parse prose.

  **Where the check runs is the design.** Not at startup: a stdio server must not reach the
  network before it has been asked to do anything. It runs only when a caller invokes
  `report_a_problem`, which is the one moment the answer is worth a round trip.
  ([#27](https://github.com/CloudSecurityAlliance/csa-google-gmail-calendar/pull/27))

## [0.4.0] - 2026-09-27

### Changed

- **Creating a default directory now takes effect on the next call, with no restart.**

  The attachment policies are built once, when the server starts, and the same object is handed
  to every tool. So a default that was absent at startup stayed absent for the whole process
  lifetime - and the server went on refusing *after somebody did exactly what it told them to*,
  with a message naming a directory that by then existed. That is a worse failure than the
  original absence, because the remedy appears not to work.

  A defaulted root that was missing is now re-checked when a tool actually needs it. `mkdir
  ~/Documents/CSA-Outbox` and the next `send_message(attachments=[...])` works.

  **Still creates nothing.** This only looks again. An explicitly configured directory that does
  not exist still raises at construction, unchanged - that is a typo, and failing loudly at
  startup is the whole reason the check lives there.

- **Disjointness is re-asked when a directory is adopted late**, not assumed. The startup check
  ran while that root did not exist, so it proved nothing about it. A directory appearing later
  can collide with the other side - `CSA_GGC_DOWNLOAD_DIR=~/Documents` with the default outbox
  nested inside it is the ordinary way that happens - and adopting without checking would reopen
  the exact hole `check_directories_disjoint` exists to close, just later and more quietly. A
  colliding late directory is refused and says why; a pair that cannot be stat'd is not adopted,
  on the same "cannot prove it safe" rule the startup check already holds.

### Internal

- The overlap test is factored into one `_roots_overlap` used by both the startup check and late
  adoption, so the two cannot drift. They ask an identical question, and a second hand-written
  copy of `is_relative_to` plus `samefile` is precisely how a case-variant hole got into the
  shell script that mirrors this logic.

  Refactoring it introduced and then caught a real regression: running the test twice - once
  outside the `try` for nesting, once inside it for identity - moved the `samefile` stat out from
  under its handler, so a directory that vanished mid-check escaped as a bare `OSError` instead
  of the refusal this function promises. The existing test for that case failed immediately.

## [0.3.0] - 2026-09-26

### Changed

- **A default directory is never created.** 0.2.0 created a defaulted root that did not exist;
  this does not. If `~/Downloads` or `~/Documents/CSA-Outbox` is absent, that direction is
  **off**, the server **starts anyway**, and it **says which directory to make**.

  The defaults themselves are unchanged (`~/Downloads`, `~/Documents/CSA-Outbox`), and either
  variable still overrides.

  Creating the directory made the feature work by writing into somebody's home because a
  program started - a side effect nobody sanctioned, for a path nobody chose. **Safe by default
  beats working by surprise.** Three options existed for a missing default - create it, refuse
  to start, or leave the direction off - and only the third neither writes unbidden nor
  punishes someone for a path they never picked.

  It also gives the send side a better opt-in than any flag would. `~/Downloads` exists on
  essentially every machine, so receiving attachments works immediately. `~/Documents/CSA-Outbox`
  exists on none, so **sending a local file stays off until a person creates that directory** -
  and creating it is a deliberate act that means "outgoing attachments, from here". The more
  dangerous direction is the one that requires the gesture.

- **An explicitly configured directory that does not exist still raises**, unchanged. That is a
  typo, and failing loudly at startup is the whole reason the check lives in the constructor.
  The split is between a path the operator asserted and one this project picked.

- **The refusal no longer says "no attachment directory is configured" when one is.** With a
  default present-but-missing that sentence was false, and it sent the reader to set a variable
  when making a directory is the shorter fix. The refusal is now the same sentence as the
  startup warning, naming the path.

### Added

- `describe_configuration` reports `attachment_directory_note` and `download_directory_note` -
  *why* a directory is null, when there is a reason worth stating. `null` alone cannot
  distinguish "the default is missing" from "nothing is configured", and the remedies differ.

- A startup warning per unusable default, on stderr beside the existing ones. A feature being
  off is tolerable; a feature being off with no statement of why is not.

### Notes

The test that asserts the two defaults are disjoint now creates both directories first, on
purpose: a missing default yields `root is None`, and `check_directories_disjoint` returns early
on a `None` root - so without those mkdirs the test would have passed by never running the check
it exists to run.

## [0.2.0] - 2026-09-26

### Changed

- **Both attachment directories now have defaults, so attachments work on a fresh install.**
  Previously `CSA_GGC_ATTACH_DIR` and `CSA_GGC_DOWNLOAD_DIR` were unset by default, which meant
  both halves of the feature were off. That is spec §3's default posture applied to the
  filesystem and it is defensible; its practical effect was that nobody used attachments.

  | variable | default |
  |---|---|
  | `CSA_GGC_DOWNLOAD_DIR` | `~/Downloads` |
  | `CSA_GGC_ATTACH_DIR` | `~/Documents/CSA-Outbox` |

  **They are two different directories on purpose, and could not be one.**
  `check_directories_disjoint` refuses at server construction when the two roots are the same or
  one nests in the other, so defaulting both to `~/Downloads` would stop the server starting.
  The reason behind that check applies harder to a default than to a misconfiguration: a
  stranger emails you a file, you save it, and it is now inside the root `send_message` attaches
  from. Shipping that as the default would be worse than shipping it as a footgun, because
  nobody would have chosen it. So the send-side default is a CSA-specific directory that
  incoming mail never writes to - empty until a person puts something in it, which is exactly
  the property that makes it safe to read from by default. ([#23](https://github.com/CloudSecurityAlliance/csa-google-gmail-calendar/issues/23))

- **A defaulted root that does not exist is created; an explicitly configured one still is
  not.** The existing behaviour - refuse a missing root at construction, so a typo fails loudly
  at startup rather than as "file not found" on the first call - is kept exactly for paths an
  operator set. A path *this project* picked is different: absence just means first run, and
  failing someone over a directory they never chose would make the default worse than none.

- **The disjointness refusal now says which path you chose.** With defaults on both sides, a
  collision can involve a directory the reader never set (`CSA_GGC_DOWNLOAD_DIR=~/Documents`
  collides with the default attach root nested inside it). The message distinguishes
  `CSA_GGC_ATTACH_DIR (...)` from `the default for CSA_GGC_ATTACH_DIR (...)`, because otherwise
  the remedy looks like changing a variable that is not in the environment.

### Added

- `describe_configuration` reports `attachment_directory_is_default` and
  `download_directory_is_default`. Same reasoning as `client_project`: an operator should not
  have to infer which configuration is live, and the remedy differs - an unwanted default is
  changed by *setting* the variable, an unwanted explicit value by changing what it is set to.

- `tests/conftest.py` redirects `HOME`/`USERPROFILE` to a temporary directory for every test.
  Found the hard way: because a defaulted root is created, `cli.main([])` in `test_mcp_cli.py`
  went down the serve path and made `~/Documents/CSA-Outbox` **on the machine running the
  suite**. Per-test redirection would work and would have to be remembered by every future test
  touching the serve path, the config defaults or the token cache - so it is done once, for
  everything.

### Notes

On a managed Windows machine `~/Documents` may be OneDrive-redirected. The default still
resolves to a real directory, so it works; it does mean an outbox can sync, which the README now
says rather than leaving to be discovered.

## [0.1.1] - 2026-09-26

### Fixed

- **`authenticate` could not be called at all.** It is the only tool here with a `Context`
  parameter (it needs `ctx.elicit_url` to hand the consent URL to the client), and every
  in-band call was refused with `does not accept unknown argument(s): ctx`. In-band
  authorization was therefore dead in 0.1.0, leaving `csa-google-gmail-calendar login` in a
  terminal as the only way to authorize.

  `_refuse_unknown_arguments` computes its accepted set from the JSON schema, and the SDK
  strips a `Context` parameter from that schema because no client supplies one — then injects
  `ctx` as a keyword argument at call time. The guard judged the SDK's own injection against a
  schema that by construction could never contain it. Injected names are now derived by
  subtraction from the raw signature and exempted, so a future injected parameter type is
  covered without editing the guard. Nothing is weakened: a client cannot supply a name that
  is absent from the wire schema.

  Not caught by 688 tests at 100% coverage because every test reaches a tool through
  `get_tool(name).fn(...)` and passes `ctx` **positionally**, while the guard inspected only
  `kwargs` — the one calling convention the real transport uses was the one no test used.
  Four regression tests, including one through `ToolManager.call_tool`, the real path.
  ([#19](https://github.com/CloudSecurityAlliance/csa-google-gmail-calendar/pull/19))

## [0.1.0] - 2026-09-26

First release. 46 tools, 686 tests at 100% coverage, and **9/9 checks against a real
Google account** — scope minimisation, HTML-only body conversion, the attachment allowlist
refusing a real symlink escape, a self-addressed send with an attachment, and
`find_free_time` naming a calendar it could not read rather than reporting it free.

### Added

- The configuration surface: `describe_configuration` (enabled capabilities, granted vs.
  required OAuth scopes, the active flavour and exactly what it hides, the configured
  attachment directory's path), `demonstration_plan` (an ordered walkthrough of every
  registered tool that writes only to the authenticated user's own mailbox and a scratch
  calendar event, never an address from an argument), and `report_a_problem` (a filable bug
  report containing no message/thread/event ids and no credentials).
- `list_history`, `get_profile`, and `whoami` - the two remaining spec §5 "Keeping up" tools
  plus a narrow, address-only convenience over the same Gmail profile call.
- `CSA_GGC_FLAVOUR=core|google|full`: restricts which tools are *registered* on top of whatever
  `CSA_GGC_CAPABILITIES` already allows. `core` is spec §5's 31-tool minimum; `google` is a
  conservative literal-name match against what Google's own official servers publish; `full`
  (default) restricts nothing further.
- CI (`.github/workflows/ci.yml`): lint (`ruff check`), type-check (`mypy`), the unit suite
  (`pytest --cov --cov-fail-under=90`) across Python 3.10-3.14, and a security gate
  (`pip-audit` + `bandit`).
- `release.yml`: PyPI Trusted Publishing (OIDC) with PEP 740 attestations, split into a
  credential-free `build` job and a minimal `publish` job that runs no project code.
- `FakeBackend.list_history` now has a seedable `history` store, so a change being reported is
  a testable branch, not only "nothing changed" (deferred from task 3).

### Fixed

- `bandit -r src` false positives on constant names/paths that merely contain the substring
  "token" (`B105`) and on two import-time sanity-check `assert`s (`B101`), suppressed inline
  with a reason - the first time this repository's dependency-security gate has been run in CI.

## [0.1.0] - 2026-09-25

Initial implementation: `Backend`/`PolicyBackend`/`Policy` seam, Gmail read/compose/send with
local-path attachments, Calendar events and invitation responses, the OAuth lifecycle
(`authenticate`/`auth_status`/`logout`, plus the `login` CLI command), and an offline test suite
against `FakeBackend`. See `docs/superpowers/specs/2026-09-01-csa-google-gmail-calendar-design.md`
for the design this implements.
