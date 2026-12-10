# Security policy

codex-switch moves logins. It keeps the Codex login of every account and the keys you give it, and its optional
service of root puts keys in a terminal. A flaw in it can expose an account or a terminal, so please report one
privately.

## Reporting a vulnerability

Use the private vulnerability reporting of GitHub, on the security advisories page of the repository. Please don't
open a public issue for it.

Say what an attacker can do, how to reproduce it, and what you tested it on: the commit of codex-switch and the
output of `codex --version`. Never send a real token or key. A made up one shows the problem as well.

## Supported versions

Only the latest commit of `main` gets fixes. There are no releases yet.

## The codex-switch-remote service

A Codex session that runs alone outside tmux keeps the account it started on until it ends, and bringing it back
takes keys in its terminal. Since Linux 6.2, only `CAP_SYS_ADMIN` can put a key in a terminal (TIOCSTI) when
`dev.tty.legacy_tiocsti` is 0. So `sudo ./install.sh --root` installs a small service of root for it, and
`sudo ./install.sh --remove-root` takes it out.

| File | What it is |
|---|---|
| `/usr/local/libexec/codex-switch/remote-keys.py` | its program, a copy of `share/root/remote-keys.py` |
| `/etc/systemd/system/codex-switch-remote.socket` | the socket `/run/codex-switch-remote.sock`, open to every user |
| `/etc/systemd/system/codex-switch-remote@.service` | what systemd starts as root for each connection |

Nothing of it runs between requests. systemd starts the program for each connection, with the connection as its
standard input and output, and it ends once it answered, after 60 seconds at most.

### What it does

A request names one Codex session: its pid, when it started, the thread it runs, whether that thread goes on with
a message, and the name its shell finds Codex by. The service presses Ctrl+D once in the session's terminal, which
ends Codex at its empty composer. Once Codex ended and its shell waits for a command again, it types there Ctrl+U,
then `codex resume` with that thread, `--no-daemon` when the session ran with it, `-C` and the thread's folder when
that is not the shell's, the message when the request asks for it, and Enter. The message is the one of
[Running Codex sessions](README.md#running-codex-sessions), written in the program. It types nothing else, and
writes no file but a mark of each session it pressed a key in.

### What it checks first

It does that only when all of these hold:

- the process runs as the user who asks, read from the socket, is called `codex` and started when the request
  says, so a pid used again is never taken for it,
- it holds the rollout of that thread, a file of that user, of a thread of its own and not of a sub-agent,
- the name to type is `codex`, or the program that process runs, never another one,
- its controlling terminal is a pseudo-terminal of that user, where it is the foreground, in raw mode, as Codex
  keeps it while it reads keys,
- every process on that terminal runs as that user, so no program of another user, a root shell the session runs
  under for one, ever reads a key it puts there. A process on a terminal of the same number in a container, which
  has pseudo-terminals of its own, is on another terminal, of another session,
- the session of that terminal is the one of a shell of that user, which runs Codex as a job of its own and takes
  the terminal back once Codex ended: `bash`, `zsh`, `fish`, `sh`, `dash`, `ash`, `ksh`, `mksh`, `tcsh`, `csh` or
  `yash`,
- it didn't do the same for that process in the last 20 seconds.

Ctrl+D goes only while all of that holds, and each key of the line only while the shell is still the foreground.
When Codex didn't end within 15 seconds, it answers `later` and presses nothing more. When the shell didn't wait for
a command again within 5 seconds, steadily for 0.3 seconds, it types nothing and answers `ended`.

### What it can't see

It reads no screen. Over a draft in the composer, Ctrl+D deletes the character after the cursor, none when the
cursor is at the end of the draft, and Codex stays. codex-switch asks again for that session only once its thread
moved on, so a draft loses one character at most, and only when the cursor sat inside it.

### How systemd runs it

It has no capability but `CAP_SYS_ADMIN`, to put a key in a terminal, `CAP_DAC_OVERRIDE`, to open the terminal and
the rollout of another user, and `CAP_SYS_PTRACE`, to read which files a process of another user holds. It gets no
new privileges, pseudo-terminals as its only devices, a read-only system, no home folders (it reads a rollout
through the file the session holds open), a `/tmp` of its own, no network, Unix sockets only, and the system calls
of a service. `systemd-analyze security codex-switch-remote@.service` rates it 2.2. Every request goes to the
journal, with what it did or why it refused: `journalctl -u 'codex-switch-remote@*'`.
