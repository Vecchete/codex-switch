#!/usr/bin/env bash
# Runs tests/mutants.py in a throwaway container, then its mutants of the service of root in another, as root with
# the capabilities the service has. Usage: tests/run-mutants.sh [SYSTEM] [-- MUTANTS ARGUMENTS]
set -u
TESTS=$(dirname "$(readlink -f "$0")")
ROOT=$(dirname "$TESTS")
system=24.04
if [ $# -gt 0 ] && [ "$1" != "--" ]; then
    system=$1
    shift
fi
[ "${1:-}" = "--" ] && shift
image=codex-switch-tests:$system-$(sha256sum "$TESTS/docker/Dockerfile" | cut -c1-12)
docker image inspect "$image" >/dev/null 2>&1 || "$TESTS/run.sh" "$system" -- test_switch.Envelope >/dev/null
docker run --rm -v "$ROOT:/src:ro" -e PYTHONDONTWRITEBYTECODE=1 "$image" \
    bash -c 'cp -r /src /home/tester/codex-switch && python3 /home/tester/codex-switch/tests/mutants.py "$@"' run "$@"
status=$?
docker run --rm --user root --cap-add SYS_ADMIN --cap-add SYS_PTRACE -v "$ROOT:/src:ro" -e PYTHONDONTWRITEBYTECODE=1 \
    "$image" bash -c 'cp -r /src /tmp/codex-switch && python3 /tmp/codex-switch/tests/mutants.py --root "$@"' run "$@" \
    || status=1
exit $status
