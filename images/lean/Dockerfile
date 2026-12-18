ARG LIBS=full
ARG RELAY_BASE_REGISTRY=public.ecr.aws/docker/library

FROM ${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b AS toolchain

ARG LEAN_VERSION=4.36.0
ARG LEAN_SHA256_X86_64=2b7ab1ed8b92d2e6abfaf41344823b510064dbc9c0260cac73eb496ab2dea6eb
ARG LEAN_SHA256_AARCH64=35471998152191ef809418ce5bf61f8fc5f209e5e3be05b48bdc4949fdb3e726

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates curl git zstd \
    && rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    case "$(uname -m)" in \
      x86_64) platform=linux; sum=$LEAN_SHA256_X86_64 ;; \
      aarch64) platform=linux_aarch64; sum=$LEAN_SHA256_AARCH64 ;; \
      *) echo "no Lean toolchain for $(uname -m)" >&2; exit 1 ;; \
    esac; \
    curl --fail --silent --show-error --location --output /tmp/lean.tar.zst \
      "https://github.com/leanprover/lean4/releases/download/v${LEAN_VERSION}/lean-${LEAN_VERSION}-${platform}.tar.zst"; \
    echo "$sum  /tmp/lean.tar.zst" | sha256sum --check --status; \
    mkdir /opt/lean; \
    tar --zstd --extract --file /tmp/lean.tar.zst --directory /opt/lean --strip-components=1; \
    rm /tmp/lean.tar.zst; \
    chmod -R go-w /opt/lean

ENV PATH=/opt/lean/bin:/usr/local/bin:/usr/bin:/bin

FROM toolchain AS export

# The trusted side's export program, linked against the toolchain's own exporter.
COPY relay-lean/Export.lean /build/Export.lean
RUN set -eu; \
    cd /build; \
    lean Export.lean -c Export.c; \
    leanc Export.c -o relay-export -lLeanExport; \
    chmod go-w relay-export

FROM export AS full

ARG LIBS_SHA256=0d9f7a2350dcef8523c246fa79f75694aa22bceabd90280e21c0846681c74816

COPY project /project
WORKDIR /project
RUN lake exe cache get

# Keep only what `lean` reads when it imports a module.
RUN set -eu; \
    for package in .lake/packages/*; do \
      name=$(basename "$package"); \
      lib="$package/.lake/build/lib/lean"; \
      [ -d "$lib" ] || continue; \
      mkdir -p "/opt/lean-libs/$name"; \
      (cd "$lib" && find . -type f ! -name '*.hash' ! -name '*.trace' ! -name '*.ilean' \
        -exec cp --parents '{}' "/opt/lean-libs/$name/" \;); \
    done; \
    rm -rf /opt/lean-libs/mathlib/Archive /opt/lean-libs/mathlib/Archive.* \
      /opt/lean-libs/mathlib/Counterexamples /opt/lean-libs/mathlib/Counterexamples.* \
      /opt/lean-libs/mathlib/MathlibTest /opt/lean-libs/mathlib/Cache /opt/lean-libs/mathlib/Cache.*; \
    chmod -R a+rX /opt/lean-libs; \
    found=$(python3 /project/digest.py /opt/lean-libs); \
    [ "$found" = "$LIBS_SHA256" ] || { echo "compiled libraries hash to $found, not $LIBS_SHA256" >&2; exit 1; }; \
    chmod -R go-w /opt/lean-libs

FROM export AS bare

RUN mkdir /opt/lean-libs

FROM ${LIBS} AS fetch

FROM ${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN pip install --no-cache-dir pytest==9.2.0 claude-agent-sdk==0.2.189 \
    && chmod 0711 /usr/local/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
    && useradd --uid 1000 --create-home --shell /bin/sh sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

COPY --from=fetch /opt/lean /opt/lean
COPY --from=fetch /opt/lean-libs /opt/lean-libs
COPY relay-lean /opt/relay-lean
RUN chmod -R go-w /opt/relay-lean
COPY --from=fetch /build/relay-export /opt/relay-lean/native/relay-export
RUN ln -s /opt/relay-lean/bin/lean /usr/local/bin/lean \
    && ln -s /opt/relay-lean/bin/lean /usr/local/bin/leanexport \
    && ln -s /opt/relay-lean/bin/lean /usr/local/bin/relay-export \
    && ln -s /opt/relay-lean/compile_project.py /usr/local/bin/relay-lean-compile \
    && ln -s /opt/relay-lean/run_tests.py /usr/local/bin/relay-lean-test
RUN mkdir /opt/relay-lean-lib \
    && (cd /opt/relay-lean && lean -DautoImplicit=false -R /opt/relay-lean \
      -o /opt/relay-lean-lib/RelayTest.olean RelayTest.lean) \
    && chmod go-w /opt/relay-lean-lib /opt/relay-lean-lib/RelayTest.olean

USER sandbox
WORKDIR /work
