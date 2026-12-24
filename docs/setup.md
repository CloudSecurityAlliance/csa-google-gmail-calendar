# Set up csa-google-gmail-calendar in your AI app

The server runs on your own computer and works as **you**: you sign in to Google in a browser, and it can then reach your
own mail and calendar. Set it up once per AI app (the Antigravity CLI and app count as one: they share their settings). The
apps on one computer share one sign-in.

**By default it can send mail and change your calendar.** To start with reading only, see step 3.

| App | Works? | How far it was checked (2026-12-24, macOS) |
|---|---|---|
| Claude Code | Yes | Used during development. Steps 2 and 4 were run on 2.1.358 |
| Claude Desktop | Should work, as documented by Anthropic | Not tried with this server |
| Codex CLI (`codex`) | Should work | Step 4 was run on 0.179.0; no tool was called from Codex |
| ChatGPT Desktop | **Not in chats** | [OpenAI says](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt) ChatGPT connects to remote servers only. Use Codex |
| Antigravity CLI (`agy`) | Should work | Step 4 was run on 1.6.2; no tool was called from it |
| Antigravity app | Should work | Uses the same file as `agy`, [according to Google](https://antigravity.google/docs/mcp/) |
| Gemini Desktop | **No** | [Google documents](https://support.google.com/gemini/answer/17209137) custom apps by server URL only. Use Antigravity |

These steps have not been checked on Windows yet, apart from the automated tests, which run there.

## 1. Before you start

- **A Google sign-in file** (`client_secret.json`), from a Google Cloud project that has the Gmail and Calendar APIs turned
  on. One person makes it once for the whole organization: see
  [Setting up the Google side](../README.md#setting-up-the-google-side). It identifies the app, not you.
- **[uv](https://docs.astral.sh/uv/getting-started/installation/).** It also fetches Python 3.14 if you don't have it.

CSA staff: [DesktopSetup](https://github.com/CloudSecurityAlliance/DesktopSetup) does the installation for you.

## 2. Install

```bash
uv tool install --python 3.14 "csa-google-gmail-calendar[mcp]"
```

Keep `[mcp]`: without it the server can't start. The same line works in PowerShell. Then find the full path of the server,
because desktop apps often can't find a bare name:

| | Command | Usual answer |
|---|---|---|
| macOS | `command -v csa-google-gmail-calendar` | `/Users/<you>/.local/bin/csa-google-gmail-calendar` |
| Windows PowerShell | `(Get-Command csa-google-gmail-calendar).Source` | `C:\Users\<you>\.local\bin\csa-google-gmail-calendar.exe` |

If nothing is found, run `uv tool update-shell` and open a new terminal.

Put the sign-in file where the server looks for it:

| | Place |
|---|---|
| macOS | `~/.csa_google_gmail_calendar/client_secret.json` |
| Windows | `%USERPROFILE%\.csa_google_gmail_calendar\client_secret.json` |

## 3. Choose what it may do, and sign in

| You want | Setting |
|---|---|
| Read only | `CSA_GGC_CAPABILITIES=mail.read,calendar.read` |
| Read, write and send. The only things it can delete for good are your unsent drafts | None: this is the default |
| Something else | See [Capabilities](../README.md#capabilities) |

Sign in **with the same setting** you will give your app, because Google asks for only the permissions that setting needs.

| | Default | Read only |
|---|---|---|
| macOS | `csa-google-gmail-calendar login` | `CSA_GGC_CAPABILITIES=mail.read,calendar.read csa-google-gmail-calendar login --force` |
| Windows PowerShell | `csa-google-gmail-calendar login` | `$env:CSA_GGC_CAPABILITIES="mail.read,calendar.read"; csa-google-gmail-calendar login --force` |

`--force` matters if you signed in before: without it, an earlier sign-in with wider permissions is kept and used. If some
of your apps read only and others don't, sign in with the default; each app is still held to its own setting.

A browser opens. Check the account and the permissions before you agree. The sign-in is saved as `token.json` in the same
folder as the file from step 2. **Anyone who has that file can use your mailbox**, so don't copy or share it.

## 4. Add it to your app

Replace `<path>` with the path from step 2, and keep the quotation marks. For the default, use the commands as they are. For
read only, add the setting as shown underneath.

**Claude Code**

```bash
claude mcp add --scope user csa-google-gmail-calendar -- '<path>'
```

Read only: `claude mcp add --scope user csa-google-gmail-calendar -e 'CSA_GGC_CAPABILITIES=mail.read,calendar.read' -- '<path>'`

**Codex CLI**

```bash
codex mcp add csa-google-gmail-calendar -- '<path>'
```

Read only: `codex mcp add csa-google-gmail-calendar --env 'CSA_GGC_CAPABILITIES=mail.read,calendar.read' -- '<path>'`

**Antigravity CLI**

```bash
agy mcp add csa-google-gmail-calendar '<path>'
```

Read only: `agy mcp add --env 'CSA_GGC_CAPABILITIES=mail.read,calendar.read' csa-google-gmail-calendar '<path>'`

**Claude Desktop and the Antigravity app** use a settings file. Add the `csa-google-gmail-calendar` entry beside any servers
already there; don't replace the file.

| App | File |
|---|---|
| Claude Desktop | **Settings → Developer → Edit Config** opens `claude_desktop_config.json` |
| Antigravity app | `~/.gemini/config/mcp_config.json`, or `%USERPROFILE%\.gemini\config\mcp_config.json` on Windows |

```json
{
  "mcpServers": {
    "csa-google-gmail-calendar": {
      "command": "<path>",
      "env": { "CSA_GGC_CAPABILITIES": "mail.read,calendar.read" }
    }
  }
}
```

That example is read only. For the default, leave out the `"env"` line and the comma before it. In JSON, write each `\` in
a Windows path twice. **Then quit the app completely and open it again.**

## 5. Check it

Ask your AI app, one line at a time. None of these changes anything:

1. *"Call csa-google-gmail-calendar whoami."* It should name the account you meant to use.
2. *"Call csa-google-gmail-calendar describe_configuration."* It says what this install may do, and what is hidden.
3. *"Use csa-google-gmail-calendar to list my mail labels."*

## 6. Sending files (optional)

The server attaches files only from one folder: `CSA-Uploads` in your home folder, unless `CSA_GGC_ATTACH_DIR` names
another. It never makes that folder: **creating it is how you turn this on.** Downloaded attachments go to your Downloads
folder, or to `CSA_GGC_DOWNLOAD_DIR`. The two must stay separate, so that a file somebody sent you can't be sent on by
mistake. `describe_configuration` shows the folders in use.

## 7. Update

```bash
uv tool upgrade csa-google-gmail-calendar
```

Then restart the AI app. Your settings and sign-in stay as they are.

## If something is wrong

| What you see | What to do |
|---|---|
| The server isn't listed | Use the full path from step 2, and restart the app completely |
| "Not authorized", or a missing permission | Run the `login` command from step 3 again, with `--force` at the end |
| The wrong account | Ask for `logout`, then sign in again and choose the right one. This changes the account for every app on the computer. To use two accounts, give one app its own `CSA_GGC_TOKEN_PATH`, and use the same setting when you sign in for it |
| A tool is missing | Ask for `describe_configuration`; it says what is hidden and why |
| Google refuses the sign-in, or `SERVICE_DISABLED` | See [If something goes wrong](../README.md#if-something-goes-wrong) |
| "Not known whether this was done" | Look in Gmail or Calendar before trying again |
| It behaves like an old version | Run `'<path>' --version` (in PowerShell, `& '<path>' --version`). If it isn't the version you upgraded to, correct `<path>` in the app's settings |
| Anything else | Ask for `report_a_problem` |
