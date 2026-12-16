# The switch protocol, version 1

How another program drives codex-switch without a terminal. The same contract is spoken by the other switches
of this family, each for its own AI tool, so a program can show and switch the accounts of all of them alike.

## Principles

1. The commands people type stay as they are. The protocol is the same verbs with `--json`, plus `protocol`,
   `group`, `add` by method and the `login` steps.
2. With `--json`, standard output carries exactly one JSON object. No prompt, no colour, no wait for a terminal.
3. A secret (a key, a token) comes on standard input, one line. Never on the command line, never printed: a key
   shows as its start, `…` and its last 4 characters.
4. The switch owns its store and its locks. A caller never reads or writes the store's files.
5. Every write to the AI tool's files keeps their mode, owner and group, follows a symbolic link to the file it
   names, and writes aside then renames.
6. Times are seconds since the epoch, UTC. Percentages are 0 to 100.
7. A command that changes nothing says `"changed": false` and exits 0, so a caller may repeat any call but `add`
   (`exists`) and `login start` (`in-progress`).

## Envelope and exit status

```json
{"protocol": 1, "ok": true, "changed": true, "message": "Codex uses work from its next session.", "notes": []}
{"protocol": 1, "ok": false, "error": {"code": "not-found", "message": "No account named work."}}
```

| Exit | `ok` | When |
|---|---|---|
| 0 | true | done, or nothing to do |
| 1 | false | refused: `error.code` says why, `error.message` says it to a person |
| 2 | false | a wrong call, `error.code` `usage` |
| 75 | false | busy, `error.code` `busy`: another run or the AI tool holds a lock; try again |

| `error.code` | Means |
|---|---|
| `usage` | the call itself is wrong |
| `busy` | a lock is held |
| `not-found` | no such account, group, method or sign-in |
| `exists` | that name is kept already, or that credential: a sign-in in any group, a key in that group. `error.account` names the account that keeps it |
| `invalid` | a secret or a field does not look right |
| `refused` | the vendor or the gateway refused it |
| `not-installed` | the AI tool is not installed |
| `unwritable` | a file of the AI tool cannot be written as it must be; nothing changed |
| `in-progress` | a sign-in is under way already |
| `expired` | the sign-in took too long |
| `active` | the account is the one in use: switch away first |
| `empty` | the group has no account |
| `signed-out` | the account's sign-in ended: `login start --renew ID` first |
| `unsupported` | the switch does not do that here |
| `internal` | anything else |

## Commands

| Command | Reads stdin | Answers |
|---|---|---|
| `protocol --json` | no | versions, the tool, capabilities, kinds and methods |
| `list --json [--group G \| --all-groups] [--refresh]` | no | the groups and the accounts |
| `use ID [--dry-run] --json` | no | the switch, by hand: rotation turns off in the account's group |
| `add --method M [--name N] [--group G] [--field K=V]... [--switch] --json` | the secret | `account`: the id added |
| `renew ID --json` | the new secret | a key account given its new key |
| `login start [--method M] [--name N] [--group G] [--switch] --json` | no | `flow`: a sign-in under way |
| `login start --renew ID --json` | no | a sign-in again to that account |
| `login state FLOW --json`, `login cancel FLOW --json` | no | `flow` |
| `delete ID --json` | no | forgotten here; never revoked at the vendor |
| `rename ID NEW --json` | no | renamed |
| `order [--group G] [ID...] [--dry-run] --json`, `order --by-kind [KIND...] --json` | no | the group's order |
| `auto [on \| off] [--group G] [--now] [--dry-run] --json`, `auto 5-hour [on \| off] [--group G] --json` | no | rotation, the 5-hour limit |
| `set ID --field K=V... [--dry-run] --json` | no | a gateway key's model fields |
| `own --field K=V... [--dry-run] --json` | no | the person's own values, see [The person's own values](#the-persons-own-values-own) |
| `group --json`, `group use G --json`, `group move ID G --json` | no | the groups |
| `refresh --json` | no | renews the sign-ins that need it |

`ID` is an account's `id`, stable across renames; its `name` is accepted too while it is unique. `G` defaults to
the active group.

## `protocol`

`versions` lists every protocol version spoken. `tool` is `{"name", "version", "commit", "harness"}`, where
`commit` is the commit the install came from (`-dirty` when its checkout had changes). `capabilities` says what it
does. `kinds[]` are `{"id", "label"}`. `methods[]` are `{"id", "kind", "label", "hint", "flow", "groups",
"fields"}`: `flow` is `secret` (`add` with stdin), `device` (`login`, a code to enter on the vendor's page) or
`code` (`login`, a link to open, then a code to paste with `login input`); `groups` are those the method may add
to; `fields[]` are what `add` asks, `secret` on stdin and the others as `--field id=value`. A field marked
`optional` may be left out, and one marked `advanced` is a setting a program gives with the key (the model a
gateway serves, say), which a form for a person may leave out.

## `list`

```json
{"protocol": 1, "ok": true, "changed": false, "group": "own", "read_at": 1797000000,
 "groups": [{"name": "own", "active": true, "auto": true, "five_hour": true, "order": "kind", "accounts": 2}],
 "active": "5f2a9c1e0b7d4e33", "held": null,
 "accounts": [{"id": "5f2a9c1e0b7d4e33", "name": "work", "group": "own", "kind": "login", "position": 1,
   "title": "ChatGPT Pro", "detail": "me@example.com", "logo": "openai", "active": true, "held": false,
   "room": true, "state": "ok", "until": null, "words": null,
   "limits": [{"id": "primary", "label": "5-hour limit", "used": 31.0, "resets_at": 1797010000},
              {"id": "secondary", "label": "Weekly limit", "used": 64.5, "resets_at": 1797300000}],
   "budget": null, "reading": {"at": 1796999900, "source": "ChatGPT", "error": null},
   "facts": [{"label": "Plan until", "at": 1799000000}], "removable": false, "renamable": true}],
 "notes": []}
```

| Field | Meaning |
|---|---|
| `groups[]` | every group: `auto` rotation on, `five_hour` counted, `order` `own` (the person's) or `kind` |
| `active` | the account the AI tool uses now |
| `held` | null: a switch by hand turns rotation off in its group, so nothing holds an account any more. An earlier version held one while rotation stayed on |
| `accounts[].room` | it could take requests now |
| `accounts[].state` | `ok`, `no-room`, `refused`, `signed-out`, `token-refused`, `unreadable`, `unknown` |
| `accounts[].until` | when `state` ends, when known |
| `accounts[].words` | the switch's own short words for the state |
| `accounts[].limits[]` | each limit, its share used and its reset |
| `accounts[].budget` | a key's spend, its budget (null: none), its currency and reset. `max` is what it may spend now: a temporary increase its gateway gives counts in it while it lasts, `increase` of it until `increase_ends_at`, else 0 and null |
| `accounts[].facts[]` | details: `value` text or `at` a moment |
| `accounts[].models` | what the account serves, always an array: model names, a gateway key's, or the vendor whose models it serves, `openai` for a sign-in, an API key and a gateway key that names no model |
| `accounts[].default_model` | a gateway key's own model, the one `use` starts; null for none and for any other account |
| `groups[].model` | the list's model: its first account's own model when it is a gateway key with one, else the person's own `model`, else Codex's own default on a sign-in; null when none is known |
| `groups[].model_resolved` | what `groups[].model` is exactly on the first account: the same name here |
| `groups[].serving` | the ids of the accounts that serve that model at that version, in the group's order |
| `groups[].waiting` | with rotation on and no account that serves the model with room: that model, `""` for a list without one; else null |
| `--refresh` | reads the vendor now, never more often than the switch's own rule |

## Sign-ins

`login start` answers at once with a `flow`; a worker of the switch signs in, in a folder of its own, so the login
in use is never touched. The caller polls `login state FLOW`:

| `flow.state` | The caller shows | Next |
|---|---|---|
| `starting`, `working` | a spinner | `login state` again |
| `device-code` | `url` and `code`, to enter on the vendor's page | `login state` until it ends |
| `enter-code` | `url` to open, a field for the code | `login input FLOW` with the code on stdin |
| `done` | the account added (`account`) | |
| `failed` | `words` | another `login start` |
| `cancelled`, `expired` | that it ended | |

One sign-in at a time; each ends after 15 minutes.

## Groups

An account is in one group; one group is active. `group use G` switches to G: its first account that serves its
model and has room when rotation is on there, else the account it used last, else its first. An empty group is
refused (`empty`). A `use` of an account of another group makes that group active. A credential found in the AI
tool's files that no account keeps is kept as a new account of the active group.

A key may be kept in several groups, once in each, as a gateway's key in a locked list and in a person's own.
Each copy is an account of its own, with its own id, place in the order and limits, and `delete` forgets one copy
alone. A sign-in is kept once, since its tokens change at each renewal. The credential in the AI tool's files
belongs to the copy of the active group. `group move ID G` refuses `exists` when G keeps that key already. A switch
that keeps a key in several groups says `copies` among its `capabilities`.

## Models

A group is a list, and the switch keeps it on one model, `groups[].model`. Two names are one model when they agree
once the route of a gateway before the last `/`, an `@...` or `:...` after it, a date, a revision `vN` and `[1m]` are
set aside: `openai/gpt-6.2-sol` is `gpt-6.2-sol`, and no `gpt-6.3-sol`. A gateway key serves its `models`, else its
own model, and one that names none serves any; a sign-in and an OpenAI API key serve the models of Codex's own
catalog, `$CODEX_HOME/models_cache.json`, whose first in priority is Codex's own default, else any of OpenAI's.

| Act | Codex runs |
|---|---|
| rotation's watch | the first account in order that serves the list's model and has room, when it is another one than the account in use, on that model in its own name: `gpt-6.2-sol` on a sign-in, `openai/gpt-6.2-sol` behind a gateway, with the efforts of the list's first account (a key's own, else the person's) less a level the catalog of the account it moves to does not list for that model (none left: none, Codex's own effort). Nothing is written where it stays. None with room: it stays, and says `No account of group G that serves M has room now.` |
| `use ID` | the account, on its own model: a gateway key's, else the person's own. Rotation turns off in its group, and a note says `Rotation is off now in group G, since you chose NAME yourself.` |
| `auto on` (`--now` is accepted and changes nothing: it always moves at once) | the first account that serves the list's model and has room, on that model, also where Codex stays |
| `order` with rotation on | the same, for the list's new first account |
| `set ID --field default_model=M` | with rotation on, the same for the list's model it gives; with rotation off, the key's new model at once when Codex uses it; otherwise nothing until a `use` |
| `group use G` | with rotation on in G, as `auto on`; else the account G used last, on its own model |

The `message` of these acts is written for a program to show as it is. It names the model only when the act changes
it, by the name the catalog of the account Codex then uses gives it: its `display_name` in a key's
`model_catalog_json`, else in Codex's `models_cache.json`, and its id where that catalog gives it none. Codex's own
default, the first model of Codex's catalog, is `its default model`:

| Act | `message` |
|---|---|
| `use ID` | `Codex uses NAME from its next session.`, or `Codex uses NAME and MODEL from its next session.` when the model changes; `NAME is in use already.` when nothing does |
| `auto on` | `Rotation is on.`, then what Codex uses from its next session when that changes: `Codex uses NAME from its next session.` as for `use` where it moves, `Codex uses MODEL from its next session.` where it stays. When nothing that serves the list's model has room, a note says so, and `groups[].waiting` |
| `auto off` | `Rotation is off.` |
| `set ID --field default_model=M`, alone | `NAME starts MODEL.`, MODEL being the model a switch to it by hand starts: M, else the person's own model, else `Codex's default model`; or what Codex uses from its next session when that changes: `Codex uses MODEL from its next session.` on the key in use, and as for `auto on`, without `Rotation is on.`, where rotation moves Codex |
| `set` of the other fields | `NAME is changed.`, or `NAME has those already.` |

A refusal `signed-out` says `NAME's sign-in ended: sign in again.` A person at the terminal reads the command that
signs it in again as well.

`set` changes a gateway key's fields but its secret, its gateway and its provider entry: `default_model` (`model`
in `add`), `models` (a JSON array of names), `model_reasoning_effort`, `plan_mode_reasoning_effort` and
`model_catalog_json`. An empty value takes a field away. On any other account, or for another field, it is refused
`invalid`; a model for a key without a provider entry too.

A model the person picks while a key is in use, as Codex's `/model` writes it, becomes the key's own model; one the
switch wrote itself never does, and neither do the efforts a move of rotation wrote. On a sign-in the pick becomes
the person's own model, which a `use` of an account without a model of its own puts back. A catalog that does not
know the model, or gives it no `supported_reasoning_levels`, drops no effort; one that gives it an empty list drops
them all. A key without a `model_catalog_json` of its own reads the levels in Codex's, which knows a model by the
same name rule as the display names.

## Dry runs

`use`, `auto on`, `order` and `set` with `--dry-run` change nothing and answer what they would do, with the notes
they would give:

```json
{"protocol": 1, "ok": true, "changed": false, "message": "Nothing changed: --dry-run says what it would do.",
 "notes": ["Rotation is off now in group proxy, since you chose team3 yourself."],
 "would": {"account": "9c1e0b7d4e335f2a", "name": "team3", "group": "proxy", "rotation": false,
           "model": "openai/gpt-6.2-sol", "switch": true,
           "sessions": [{"name": "019b2f4e-...", "where": "app-server", "reached": true,
                         "from": "openai/gpt-6.1-terra", "to": "openai/gpt-6.2-sol"}]}}
```

| Field | Meaning |
|---|---|
| `would.account`, `would.name` | the account Codex would use |
| `would.model` | the model Codex would read, `model` of `config.toml`; null for Codex's own default |
| `would.rotation` | rotation in the group after it |
| `would.switch` | the login would change |
| `would.sessions[]` | each Codex session that runs: its thread, `where` (`app-server`, `tmux`, `terminal`, `exec`), whether the switch brings it to the new login (`reached`: never when the login stays, and a session keeps the model it started on until it starts again), and the model before and after |

## What codex-switch owns

| Group | It writes | It leaves alone |
|---|---|---|
| any | `auth.json` | everything else |
| a gateway key with a provider entry | that entry's `experimental_bearer_token` line | the entry's other lines, `model_provider`, the model names |
| a gateway key added with `model` (and `provider`) | also the top-level `model_provider`, `model`, `model_reasoning_effort`, `plan_mode_reasoning_effort` and `model_catalog_json` it was given, while it is in use | their values before, which come back when an account that carries none takes its place |
| any, at a move of rotation | the top-level `model`: the list's model in the account's own name; `model_reasoning_effort` and `plan_mode_reasoning_effort`: the first account's, less a level the account's catalog (a key's `model_catalog_json`, else Codex's own `models_cache.json`) does not list for that model, absent when none is left | the person's own, which come back with a `use` of an account without a model of its own; the account's `model_provider` and `model_catalog_json`, which stay its own |

A model or an effort picked while such a key is in use, as Codex's `/model` writes them, stays with the key. The
switch says it owns `model` per key with the capability `owns-models`, and the rest of this part with `set`,
`model-set`, `auto-now` and `dry-run`.

### The person's own values, `own`

A program that wrote its own `model_provider`, `model`, efforts or `model_catalog_json` in `config.toml` gives the
person's own with `own --field K=V...` before its first `set`: otherwise codex-switch keeps the program's values aside
as the person's at its next write, and puts them back on a sign-in. A value given replaces the one kept aside for its
key. Where none is kept yet, codex-switch keeps the value given in place of what `config.toml` holds at its next write
of the key, or when Codex leaves an account that carries the key, unless `config.toml` holds another one by then than
at `own`: a pick of the person's. An empty value means the person had none, and the key goes when an account that
carries none takes Codex's place. `own` writes nothing in `config.toml`, refuses another key `invalid`, and keeps
nothing with `--dry-run`. Its answer:

```json
{"protocol": 1, "ok": true, "changed": true, "message": "codex-switch keeps these as your own.", "notes": [],
 "own": {"model_provider": null, "model": "gpt-6.1-terra", "model_reasoning_effort": "high",
         "plan_mode_reasoning_effort": null, "model_catalog_json": null}}
```

`changed` is false when codex-switch kept these already. `own` gives each key's value as the person's own then: the
one kept aside or given, else the one `config.toml` holds. The capability `own-values` says `own` is taken.

## Versioning

New optional fields may appear in version 1; a caller ignores what it does not know. A field removed or changed
in meaning makes version 2, and a switch keeps answering version 1 for a year after it speaks 2.
