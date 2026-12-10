# Reference sandbox image for orchid-coding.
#
# A repository whose verifier needs a real toolchain supplies its own image:
# either coding.sandbox.image in the coding config, or a Dockerfile.coding at
# the repository root. This image only covers the CLI smoke path and the
# benchmark fixtures, so it carries git and coreutils and nothing else. /bin/sh
# is Debian's dash; the sandbox interface never invokes it.
FROM debian:12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    HOME=/tmp \
    GIT_CONFIG_NOSYSTEM=1 \
    GIT_TERMINAL_PROMPT=0

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates coreutils git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace

# The backend starts the container with its own sleep entrypoint; this CMD keeps
# a manual `docker run` of the image alive for inspection.
CMD ["sleep", "infinity"]
