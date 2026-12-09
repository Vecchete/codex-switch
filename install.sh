#!/usr/bin/env bash
# Installs codex-switch for this user, or updates it in place: the command in ~/.local/bin, its files in
# ~/.local/share/codex-switch, the bash completion, and two systemd user timers. It copies only what differs, and
# never touches the accounts kept in ~/.codex-accounts nor Codex's own files.
#
# Usage: ./install.sh [--no-packages] [--check] [--remove]
#   --no-packages  install no system package (codex-switch needs python3 only, which it never installs)
#   --check        say what differs from this checkout, change nothing
#   --remove       remove what the install put in place; the accounts stay in ~/.codex-accounts
set -eu
ROOT=$(dirname "$(readlink -f "$0")")
SHARE=$HOME/.local/share/codex-switch
BIN=$HOME/.local/bin
COMPLETION=$HOME/.local/share/bash-completion/completions
UNITS=$HOME/.config/systemd/user
check=0
remove=0
for option in "$@"; do
    case $option in
        --no-packages) ;;
        --check) check=1 ;;
        --remove) remove=1 ;;
        -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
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
