#!/usr/bin/env bash
# Installs codex-switch for this user, or updates it in place: the command in ~/.local/bin, its files in
# ~/.local/share/codex-switch, the bash completion, and two systemd user timers. It copies only what differs, and
# never touches the accounts kept in ~/.codex-accounts nor Codex's own files.
#
# Usage: ./install.sh [--no-packages] [--check] [--remove]
#        sudo ./install.sh --root | --remove-root
#        ./install.sh --check-root
#   --no-packages  install no system package (codex-switch needs python3 only, which it never installs)
#   --check        say what differs from this checkout, change nothing
#   --remove       remove what the install put in place; the accounts stay in ~/.codex-accounts
#   --root         install the codex-switch-remote service, root's, which brings back the Codex sessions outside
#                  tmux after a switch: SECURITY.md says what it may do
#   --remove-root  take that service out again
#   --check-root   say whether that service is installed as this checkout has it and runs, change nothing: exit 0
#                  when it is, 1 when --root is due, 3 where no systemd runs, so it can't
set -eu
ROOT=$(dirname "$(readlink -f "$0")")
SHARE=$HOME/.local/share/codex-switch
BIN=$HOME/.local/bin
COMPLETION=$HOME/.local/share/bash-completion/completions
UNITS=$HOME/.config/systemd/user
# The codex-switch-remote service, root's. CODEX_SWITCH_SYSTEM puts it under a scratch folder, for the tests.
SYSTEM=${CODEX_SWITCH_SYSTEM:-}
SYSTEM_UNITS=$SYSTEM/etc/systemd/system
LIBEXEC=$SYSTEM/usr/local/libexec/codex-switch
check=0
remove=0
root_step=""
check_root=0
for option in "$@"; do
    case $option in
        --no-packages) ;;
        --check) check=1 ;;
        --remove) remove=1 ;;
        --root|--remove-root) root_step=$option ;;
        --check-root) check_root=1 ;;
        -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) printf 'install.sh: no option %s\n' "$option" >&2; exit 2 ;;
    esac
done

if ! command -v python3 >/dev/null 2>&1; then
    printf 'install.sh: codex-switch needs python3 (3.8 or newer).\n' >&2
    exit 1
fi

systemd_user() {
    command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1
}

# The commit this checkout is at, -dirty when it has changes; an archive without .git keeps it in version.
version_of() {
    local commit
    if [ -d "$ROOT/.git" ] && commit=$(git -C "$ROOT" rev-parse --verify --quiet HEAD 2>/dev/null); then
        if [ -n "$(git -C "$ROOT" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
            commit+=-dirty
        fi
        printf '%s\n' "$commit"
    elif [ -f "$ROOT/version" ]; then
        head -n 1 "$ROOT/version"
    else
        printf 'unknown\n'
    fi
}

# What goes where: source, destination, mode.
manifest() {
    local file
    for file in "$ROOT"/codex_switch/*.py; do
        printf '%s\t%s\t644\n' "$file" "$SHARE/codex_switch/$(basename "$file")"
    done
    printf '%s\t%s\t755\n' "$ROOT/bin/codex-switch" "$SHARE/bin/codex-switch"
    printf '%s\t%s\t644\n' "$ROOT/share/completion.bash" "$COMPLETION/codex-switch"
    for file in "$ROOT"/share/systemd/*; do
        printf '%s\t%s\t644\n' "$file" "$UNITS/$(basename "$file")"
    done
}

# The service of root: source, destination, mode.
root_manifest() {
    printf '%s\t%s\t755\n' "$ROOT/share/root/remote-keys.py" "$LIBEXEC/remote-keys.py"
    printf '%s\t%s\t644\n' "$ROOT/share/root/codex-switch-remote.socket" "$SYSTEM_UNITS/codex-switch-remote.socket"
    printf '%s\t%s\t644\n' "$ROOT/share/root/codex-switch-remote@.service" \
        "$SYSTEM_UNITS/codex-switch-remote@.service"
}

# Whether the service of root is installed as this checkout has it and runs, for a program that installs
# codex-switch and runs --root when it is not. It needs no root.
if [ "$check_root" = 1 ]; then
    if ! systemctl show-environment >/dev/null 2>&1; then
        printf "No systemd runs here, so the codex-switch-remote service can't.\n"
        exit 3
    fi
    state=0
    while IFS=$'\t' read -r source destination _mode; do
        if [ ! -e "$destination" ]; then
            printf 'missing: %s\n' "$destination"
            state=1
        elif ! cmp -s "$source" "$destination"; then
            printf 'differs: %s\n' "$destination"
            state=1
        fi
    done < <(root_manifest)
    if [ "$state" = 0 ] && ! { systemctl is-enabled --quiet codex-switch-remote.socket \
            && systemctl is-active --quiet codex-switch-remote.socket; }; then
        printf 'stopped: codex-switch-remote.socket\n'
        state=1
    fi
    exit "$state"
fi

# The service of root, and nothing else: it puts the keys that bring a Codex session back in a terminal outside
# tmux, which only root can.
if [ -n "$root_step" ]; then
    if [ "$(id -u)" -ne 0 ] && [ -z "$SYSTEM" ]; then
        printf 'install.sh: %s needs root: sudo %s %s\n' "$root_step" "$0" "$root_step" >&2
        exit 1
    fi
    if [ "$root_step" = --remove-root ]; then
        systemctl disable --now codex-switch-remote.socket >/dev/null 2>&1 || true
        removed=0
        while IFS=$'\t' read -r _source destination _mode; do
            if [ -e "$destination" ]; then
                rm -f -- "$destination"
                removed=1
                printf 'removed %s\n' "$destination"
            fi
        done < <(root_manifest)
        rmdir "$LIBEXEC" 2>/dev/null || true
        if [ "$removed" = 1 ]; then
            systemctl daemon-reload >/dev/null 2>&1 || true
        else
            printf 'The codex-switch-remote service is not installed.\n'
        fi
        exit 0
    fi
    if ! systemctl show-environment >/dev/null 2>&1; then
        printf "install.sh: no systemd runs here, so the codex-switch-remote service can't. On WSL, set systemd=true\n" >&2
        printf 'under [boot] in /etc/wsl.conf, run wsl --shutdown in Windows, then sudo %s --root again.\n' "$0" >&2
        exit 1
    fi
    installed=0
    socket_changed=0
    while IFS=$'\t' read -r source destination mode; do
        if [ -f "$destination" ] && cmp -s "$source" "$destination"; then
            continue
        fi
        mkdir -p "$(dirname "$destination")"
        install -m "$mode" "$source" "$destination.new"
        mv -f "$destination.new" "$destination"
        installed=1
        case $destination in *.socket) socket_changed=1 ;; esac
        printf 'installed %s\n' "$destination"
    done < <(root_manifest)
    [ "$installed" = 0 ] || systemctl daemon-reload
    if [ "$socket_changed" = 1 ] && systemctl is-active --quiet codex-switch-remote.socket; then
        systemctl restart codex-switch-remote.socket
    fi
    systemctl enable --now codex-switch-remote.socket >/dev/null 2>&1 \
        || printf 'Could not start codex-switch-remote.socket: systemctl enable --now codex-switch-remote.socket\n'
    [ "$installed" = 1 ] || printf 'The codex-switch-remote service is installed as this checkout has it.\n'
    exit 0
fi

# The service of root, when it is installed, differs from this checkout: only sudo ./install.sh --root updates it.
root_differs() {
    [ -e "$SYSTEM_UNITS/codex-switch-remote.socket" ] || return 1
    local source destination _mode
    while IFS=$'\t' read -r source destination _mode; do
        cmp -s "$source" "$destination" || return 0
    done < <(root_manifest)
    return 1
}

VERSION_FILE=$(mktemp)
trap 'rm -f "$VERSION_FILE"' EXIT
version_of > "$VERSION_FILE"

if [ "$remove" = 1 ]; then
    if systemd_user; then
        systemctl --user disable --now codex-switch-watch.timer codex-switch-refresh.timer >/dev/null 2>&1 || true
    fi
    manifest | while IFS=$'\t' read -r _source destination _mode; do
        [ -e "$destination" ] && rm -f -- "$destination"
    done
    [ -L "$BIN/codex-switch" ] && rm -f -- "$BIN/codex-switch"
    rm -f -- "$SHARE/version"
    rmdir "$SHARE/codex_switch" "$SHARE/bin" "$SHARE" 2>/dev/null || true
    systemd_user && systemctl --user daemon-reload >/dev/null 2>&1 || true
    printf 'codex-switch is removed. The accounts stay in %s.\n' "${CODEX_SWITCH_HOME:-$HOME/.codex-accounts}"
    if [ -e "$SYSTEM_UNITS/codex-switch-remote.socket" ]; then
        printf 'The codex-switch-remote service stays. To take it out: sudo %s --remove-root\n' "$0"
    fi
    exit 0
fi

differs=0
changed_units=0
while IFS=$'\t' read -r source destination mode; do
    if [ -f "$destination" ] && cmp -s "$source" "$destination"; then
        continue
    fi
    differs=1
    if [ "$check" = 1 ]; then
        printf 'differs: %s\n' "$destination"
        continue
    fi
    mkdir -p "$(dirname "$destination")"
    install -m "$mode" "$source" "$destination.new"
    mv -f "$destination.new" "$destination"
    case $destination in "$UNITS"/*) changed_units=1 ;; esac
done < <(manifest)
if ! { [ -f "$SHARE/version" ] && cmp -s "$VERSION_FILE" "$SHARE/version"; }; then
    differs=1
    if [ "$check" = 1 ]; then
        printf 'differs: %s\n' "$SHARE/version"
    else
        install -m 644 "$VERSION_FILE" "$SHARE/version"
    fi
fi
if [ "$(readlink "$BIN/codex-switch" 2>/dev/null)" != "$SHARE/bin/codex-switch" ]; then
    differs=1
    if [ "$check" = 1 ]; then
        printf 'differs: %s\n' "$BIN/codex-switch"
    else
        mkdir -p "$BIN"
        ln -sfn "$SHARE/bin/codex-switch" "$BIN/codex-switch"
    fi
fi
if [ "$check" = 1 ]; then
    if root_differs; then
        differs=1
        printf 'differs: the codex-switch-remote service. Update it with: sudo %s --root\n' "$0"
    fi
    [ "$differs" = 0 ] && printf 'codex-switch is installed as this checkout has it.\n'
    exit "$differs"
fi
if systemd_user; then
    [ "$changed_units" = 1 ] && systemctl --user daemon-reload
    systemctl --user is-enabled --quiet codex-switch-refresh.timer 2>/dev/null \
        || systemctl --user enable --now codex-switch-refresh.timer >/dev/null 2>&1 || true
fi
if [ "$differs" = 1 ]; then
    printf 'codex-switch %s is installed. Run codex-switch to see the accounts.\n' "$(cat "$VERSION_FILE")"
    case ":$PATH:" in *":$BIN:"*) ;; *) printf 'Add %s to your PATH to run it by its name.\n' "$BIN" ;; esac
fi
if root_differs; then
    printf 'The codex-switch-remote service differs from this checkout. Update it with: sudo %s --root\n' "$0"
fi
