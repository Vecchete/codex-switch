# codex-switch

Keep several Codex accounts and keys on one Linux machine, and switch the one Codex uses with one command.
ChatGPT sign-ins, OpenAI API keys and the keys of LLM gateways such as LiteLLM are all accounts, and nothing
else changes: the same `~/.codex`, the same config, rules, MCP servers and sessions for every account.

```text
$ codex-switch personal
Codex uses personal from its next session.
```

codex-switch is an independent project. It is not made or endorsed by OpenAI. It works on the file where Codex
keeps its login, so an update of Codex can break it. [Compatibility](#compatibility) lists the versions it was
tested with.

## Contents

- [Why](#why)
- [Features](#features)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Usage](#usage)
- [What a switch changes](#what-a-switch-changes)
- [Gateway keys](#gateway-keys)
- [Groups](#groups)
- [Rotation](#rotation)
- [Running Codex sessions](#running-codex-sessions)
- [Your data](#your-data)
- [For programs](#for-programs)
- [Limitations](#limitations)
- [Compatibility](#compatibility)
- [Uninstall](#uninstall)
- [Tests](#tests)
- [License](#license)

## Why

Codex keeps one login per `CODEX_HOME`. With more than one account, the usual ways to change have a cost:

- `codex logout` and `codex login` every time: each change asks for a sign-in, and `codex login` revokes the
  login it replaces, so the account you leave has to sign in again next time.
- One `CODEX_HOME` per account: each account then has its own config, rules, MCP servers and sessions.

codex-switch keeps every account signed in and swaps only the login.

## Features

- One command switches Codex, from any folder. New Codex sessions and Codex's background app server take the new
  account at once, and the sessions that run go on with it: see [Running Codex sessions](#running-codex-sessions).
- Sign-ins happen beside the login in use, never over it: nothing is logged out or revoked to add an account.
- The tokens Codex renews go back to the account they belong to, told by the ChatGPT account and user, never by
  which account is marked in use, so a Codex that started before a switch can't save its login into another
  account.
- `list` shows what each account has left: its 5-hour and weekly windows for a ChatGPT sign-in, as Codex's
  `/status` shows them, its budget for a gateway key, with the temporary increase its gateway gives while it
  lasts. The credit of an OpenAI API key is not readable, and it says so.
- Rotation, once you turn it on: when the account in use has no room left, Codex moves to the next account with
  room, in the order you set. The 5-hour limit counts, unless you say otherwise.
- Sign-ins are renewed in the background before they grow too old. The login in use too, while no Codex session
  runs: a session that runs renews it at its next request, as Codex does, and a Codex that starts later reads the
  renewed tokens.
- Groups, for keys that belong together, and a JSON interface for programs that drive it.
- No key or token is ever printed or put on a command line.

## Requirements

- Linux. macOS and Windows are not supported yet.
- Python 3.8 or later, and Codex, with `codex` in the `PATH`.
- tmux 3.0 or later, or outside tmux the codex-switch-remote service with systemd, only to bring back a Codex
  session that runs alone, see [Running Codex sessions](#running-codex-sessions).
- Codex keeping its login in `auth.json`: `cli_auth_credentials_store` unset or `"file"` in `config.toml`. With
  `"keyring"`, codex-switch says so and changes nothing.
- A systemd user session for the background timers. Without one, everything else works: rotation then acts when
  `codex-switch watch` runs.

## Install

```bash
git clone https://github.com/Vecchete/codex-switch.git
cd codex-switch
./install.sh
```

| File | Installed to |
|---|---|
| `codex_switch/`, `bin/codex-switch` | `~/.local/share/codex-switch/`, linked from `~/.local/bin/codex-switch` |
| `share/completion.bash` | `~/.local/share/bash-completion/completions/codex-switch` |
| `share/systemd/*` | `~/.config/systemd/user/` |

It installs no system package and needs no root. To update, pull and run it again: it copies only what changed,
and never touches your accounts. `./install.sh --check` lists what differs and changes nothing.

For the Codex sessions that run alone outside tmux, `sudo ./install.sh --root` installs the codex-switch-remote
service, root's: its program in `/usr/local/libexec/codex-switch/`, its socket and its service in
`/etc/systemd/system/`. It needs systemd. [SECURITY.md](SECURITY.md) says what it may do. `./install.sh` says
when the service differs from the checkout, and only `sudo ./install.sh --root` updates it.
`sudo ./install.sh --remove-root` takes it out. `./install.sh --check-root` needs no root and changes nothing: it
exits 0 when the service is installed as the checkout has it and runs, 1 when `--root` is due, and 3 where no
systemd runs, for a program that installs codex-switch and its service.

## Quick start

```bash
codex-switch                      # the login Codex has now is kept, as an account named after its e-mail
codex-switch login --name work    # sign in to another ChatGPT account with a device code
codex-switch work                 # switch to it
codex-switch auto on              # move on by itself when an account has no room left
```

`codex-switch login` shows a page and a code: open the page anywhere, sign in to ChatGPT and enter the code.
ChatGPT may ask you to allow device code sign-in for Codex in its security settings first.

## Usage

| Command | What it does |
|---|---|
| `codex-switch` | the accounts, the one in use marked `*`, with what each has left |
| `codex-switch NAME`, `use NAME` | switch Codex to NAME, and turn rotation off in its group |
| `login [--name N] [--switch]` | sign in to ChatGPT with a device code, here |
| `login --renew NAME` | sign in again to an account whose sign-in ended |
| `add --method api-key [--name N]` | keep an OpenAI API key, read from standard input |
| `add --method gateway-key --field base_url=URL [--field provider=ENTRY] [--field model=M]` | keep a gateway key, see [Gateway keys](#gateway-keys) |
| `renew NAME` | give a key account its new key, from standard input |
| `set NAME --field K=V...` | an account's own model, `default_model`; a gateway key's `models` too, see [Gateway keys](#gateway-keys) |
| `own --field K=V...` | your own `model_provider`, `model`, efforts and `model_catalog_json`, for a program that wrote its own in `config.toml` |
| `rename NAME NEW`, `delete NAME` | rename, or forget an account here; nothing is revoked |
| `order NAME...`, `order --by-kind` | the order rotation follows: yours, or sign-ins, gateway keys, then API keys |
| `auto on\|off`, `auto 5-hour on\|off` | rotation, and whether the 5-hour limit counts for it |
| `use`, `auto on`, `order`, `set` with `--dry-run` | what it would do, nothing changed |
| `group`, `group use G`, `group move NAME G` | see [Groups](#groups) |
| `list --refresh` | read the limits now, no more often than the vendor allows |
| `refresh` | renew the sign-ins that wait, as the timer does |

A key is read from standard input, never from the command line: `codex-switch add --method api-key --name ci`
asks for it, and `printf '%s\n' "$KEY" | codex-switch add --method api-key --name ci` passes it.

## What a switch changes

- `$CODEX_HOME/auth.json` (`~/.codex/auth.json`) holds the account's login. When it is a symbolic link, the link
  stays and the file it names is written, with its mode, owner and group.
- For a gateway key with a provider entry, the `experimental_bearer_token` line of that entry in `config.toml`: the
  key's token while it is in use, emptied when Codex leaves it for an account of another entry or a sign-in, so that a
  session left there stops at its next request instead of spending the key.
  The entry's other lines are yours. `model_provider` and the model names are yours too, unless the key carries
  a model: see [Gateway keys](#gateway-keys).
- Codex's background app server restarts, when it runs, to take the new login. Rotation's watch waits for the
  restart, which runs in a scope of its own of your systemd when one runs, so that the end of the timer's service
  does not end it. At each look the watch also asks the app server which account it runs with, and restarts it
  when that is not the account in use, as a restart that did not happen leaves it.
- The Codex sessions that run go on with the new account, see [Running Codex sessions](#running-codex-sessions).

Both files are written aside, then renamed in place, under Codex's own locks (`auth.lock` and `auth.json.lock`),
so a Codex that renews its tokens at that moment waits, and never writes its login over the switch.

## Gateway keys

A gateway such as LiteLLM gives each person or team a key, and Codex reaches it through a provider entry of
`config.toml`:

```toml
model_provider = "gateway"

[model_providers.gateway]
name = "Team gateway"
base_url = "https://gateway.example.com/v1"
experimental_bearer_token = "..."
wire_api = "responses"
```

Keep each key with the entry it goes to: `--field provider=gateway`. A switch to it writes its token there and in
`auth.json`. A key that such an entry already carries is recognised as a gateway key the first time
codex-switch runs. `list` shows its budget when the gateway answers `/key/info`, as LiteLLM does, with the temporary
increase the gateway gives it while that lasts: LiteLLM keeps the increase in the key's metadata,
`temp_budget_increase` until `temp_budget_expiry`, and adds it to the budget until then. Once it ends, the budget
alone counts again.

When your sign-ins and a gateway take turns, the gateway's key can carry what Codex needs to reach it:
`--field model=M`, and if you like `--field model_reasoning_effort=E`, `--field plan_mode_reasoning_effort=E`
and `--field model_catalog_json=FILE`. While it is in use, those settings and `model_provider` (its entry) are
Codex's top-level settings. A switch to a sign-in puts back what they were before. A model you pick with `/model`
meanwhile stays with the key.

That model is the key's own, the one a switch to it by hand starts. `set NAME --field default_model=M` changes it
later, and an empty value takes it away. `set NAME --field models='["M1", "M2"]'` says which models the gateway
lets the key use, as its `/v1/models` lists them; without it, a key serves its own model alone, and a key that names
no model serves any. The efforts and the catalog change the same way.

A sign-in or an API key gets a model of its own the same way, one of Codex's catalog:
`set NAME --field default_model=M`. A switch to it, by hand or by rotation, starts that model, and a model you pick
with `/model` while it is in use becomes it. Without one, a switch to it puts back your own model. Its efforts stay
yours, and the sessions already running keep the model they run.

## Groups

Every account is in one group, `own` unless you say otherwise. One group is active: Codex uses an account of it,
and rotation moves only within it. `group use G` switches to group G, on its first account with room when rotation
is on there (see [Rotation](#rotation)), on the account it used last otherwise, and on that account's own model. A
group without an account is refused, so Codex is never left on an account of another group. `group move NAME G`
moves an account; moving the one in use makes its new group the active one.

A key can be in several groups, once in each: add it to each, and each copy has its own place in the order and its
own limits. A ChatGPT sign-in is kept once, since its tokens change at each renewal.

## Rotation

`codex-switch auto on` turns it on for the active group, and a timer looks every 5 minutes. An account has room
while its week is not used up, its 5-hour window too unless `auto 5-hour off`, a gateway key is under its budget
and the increase it may have, and its sign-in did not end.

A group is a list. Rotation uses its first account with room, in your order (`order NAME...`) or by kind, whatever
models it serves, and starts that account's own model there, as a switch by hand does: a gateway key's own model and
efforts, else the model you set Codex on (`model` in `config.toml`), else Codex's own default, the first of the
catalog Codex keeps in `models_cache.json`. When no account has room, rotation stays where it is and says so;
`list --json` gives it as the group's `waiting`. In your order, once an earlier account has room again, rotation goes
back to it; by kind, the account in use stays while it has room, ahead of the others of its kind.

`auto on` moves Codex at once to that account. So does a new order while rotation is on. A new model of the key
Codex uses applies at once, by hand or by rotation; one of another key, at the next switch to it. A switch you make
by hand turns rotation off in that group and says so: Codex then runs the account's own model, a key's, else yours,
until you turn rotation on again.

## Running Codex sessions

Codex keeps its login in memory, so a switch brings the sessions that run along.

A session of the Codex command line runs on Codex's background app server, unless Codex runs it alone. The app
server restarts to take the new account, and the session reconnects by itself: its next message goes out on the new
account. When the limit of the account the switch left stopped its last turn, codex-switch has it go on: once the
session is back on the app server, it queues this message for it there (`codex queue`), once, and the work carries
on without a `continue` typed:

> Resume after the account change: this session's Codex account reached its usage limit, so Codex now runs on
> another account, and the last turn stopped before its end.
> Continue where you left off. Check what was already done before you repeat a step.

Codex runs a session alone with `--no-daemon`, a setting given on its command line (`-c`), a profile and a few more.
Such a session keeps the account it started on until it renews its token, then stops with "Your access token could
not be refreshed because you have since logged out or signed in to another account". So codex-switch ends it and
resumes it once it waits: Ctrl+D, which Codex takes for quit at its empty composer, then `codex resume` with the
session's id typed at its shell, with the message above when a limit stopped its last turn. Ctrl+U goes first, so
that what was typed at the shell meanwhile doesn't run with it.

In tmux, codex-switch does that in the session's pane, once the pane shows the composer empty. A Codex that asks
for Ctrl+D twice gets the second press while it says so. When Codex was the pane's own program, the pane runs
`codex resume` in its place. A session that works, waits on you, holds a draft or sits in a pane scrolled back is
left until it waits: the watch looks again every 5 minutes, and after a switch by hand codex-switch looks every 10
seconds, an hour at most.

Outside tmux, in another terminal, over SSH or in an editor's terminal, only root can put a key in a terminal (Linux
6.2 and later). The codex-switch-remote service does it there, once `sudo ./install.sh --root` installed it, for a
session that runs as a job of its shell: Ctrl+D once the session's last turn ended and nothing was written to it for
10 seconds, and the resume once its shell waits for a command again. It can't see the screen. Over a draft, Ctrl+D
deletes the character after the cursor, none when the cursor is at the end, and Codex stays: that session gets no
other Ctrl+D until its thread moves on. [SECURITY.md](SECURITY.md) says what else the service checks first.

Without the service, or when Codex is its terminal's own program with no shell to come back to, a session that runs
alone outside tmux stays on its account, and the switch says how many: restart them, or `codex resume`. Rotation
switches when the account in use has no room left, when those sessions are stopped by the limit anyway.

`~/.codex-accounts/.sessions.log` says what was done.

## Your data

Everything stays in `~/.codex-accounts` (`CODEX_SWITCH_HOME`), readable by you alone: a file per account with its
login, the groups and settings, the last limits read, and what a switch still has to do for the Codex sessions that
run. A sign-in runs in a folder of its own there, removed when it ends. The codex-switch-remote service keeps only
which sessions it pressed a key in, for an hour, in `/run/codex-switch-remote`, and writes each request to the
journal. codex-switch talks to `auth.openai.com` to renew a sign-in, to `chatgpt.com` to read the limits, to
`api.openai.com` to check an API key you add, and to your gateway. Nothing else leaves the machine.

## For programs

Every command takes `--json`: one JSON object on standard output, `{"protocol": 1, "ok": true, ...}`, or
`{"protocol": 1, "ok": false, "error": {"code": ..., "message": ...}}`. Exit status 0 done, 1 refused, 2 a wrong
call, 75 busy. `codex-switch protocol --json` says what it speaks. Sign-ins for programs are `login start`, then
`login state FLOW` until it ends. `list --json` gives whether each group's rotation waits for an account with room,
and `--dry-run` on `use`, `auto on`, `order` and `set` says what the act would do, the Codex sessions that run
included: the model each runs, which it keeps, and whether it stops at its next request on the account Codex goes to.
The message of `use`, of `auto on` and `off` and of a key's new model is written for a program to show as it is: it
names the model only when the act changes it, by the name its catalog gives it. A refusal's message names no
command; a person at the terminal reads it with the command. A program that wrote its own model or provider in
`config.toml` gives the person's own with `own` before its first `set`, so that a sign-in gets theirs back.
[docs/protocol.md](docs/protocol.md) has the whole contract.

## Limitations

- A Codex session that runs alone, not on the app server, outside tmux, keeps its account until it ends, unless the
  codex-switch-remote service is installed, and that service can't see the screen: see
  [Running Codex sessions](#running-codex-sessions).
- The credit of an OpenAI API key cannot be read.
- Rotation looks every 5 minutes; it does not move a request that already met a limit.
- ChatGPT's device code sign-in must be allowed for the account.

## Compatibility

Tested with Codex 0.175.0 on Ubuntu 22.04, 24.04 and 26.04, and Debian 12 and 13.

## Uninstall

```bash
./install.sh --remove
```

The accounts stay in `~/.codex-accounts`. Remove that folder too to forget them. When you installed the
codex-switch-remote service, `sudo ./install.sh --remove-root` takes it out.

## Tests

The suites run in throwaway containers, never on your machine: `tests/run.sh` (all the systems) or
`tests/run.sh 24.04`. The suite of the codex-switch-remote service runs a second time there, as root with the
capabilities the service has. `tests/run-mutants.sh` breaks one guard at a time and checks that a test catches each.

## License

MIT, see [LICENSE](LICENSE).
