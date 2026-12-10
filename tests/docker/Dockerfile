# A throwaway system to run the tests in: the suites never run on the machine of the person who runs them.
ARG BASE=ubuntu:24.04
FROM ${BASE}
ARG CODEX_VERSION=0.175.0
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8
# tmux: the sessions that run alone are brought back in their tmux pane.
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends python3 ca-certificates curl procps tmux >/dev/null \
    && rm -rf /var/lib/apt/lists/*
# The real Codex, from its npm package for this platform, for the suite that checks codex-switch against it.
RUN curl -fsSL "https://registry.npmjs.org/@openai/codex/-/codex-${CODEX_VERSION}-linux-x64.tgz" -o /tmp/codex.tgz \
    && mkdir -p /opt/codex \
    && tar -xzf /tmp/codex.tgz -C /opt/codex package/vendor/x86_64-unknown-linux-musl/bin/codex \
    && install -m 0755 /opt/codex/package/vendor/x86_64-unknown-linux-musl/bin/codex /usr/local/bin/codex-real \
    && rm -rf /tmp/codex.tgz /opt/codex
RUN useradd --create-home --shell /bin/bash tester
USER tester
WORKDIR /home/tester
