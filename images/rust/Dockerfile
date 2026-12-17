ARG RELAY_BASE_REGISTRY=public.ecr.aws/docker/library
FROM ${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
        amd64) arch=x86_64; sum=cf0d1dc00dbccc0bc63ec0bdb3da8bafe3e969cb3fbfa36dc5e6205467a50fea ;; \
        arm64) arch=aarch64; sum=480fe52727ce7372f0b2597c24e462bb3f25d1dc534a05c3e003cf7254e69153 ;; \
        *) echo "no Rust release is pinned for this architecture" >&2; exit 1 ;; \
    esac; \
    name="rust-1.100.1-${arch}-unknown-linux-gnu"; \
    mkdir /tmp/rust; \
    python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" \
        "https://static.rust-lang.org/dist/${name}.tar.xz" /tmp/rust.tar.xz; \
    echo "${sum}  /tmp/rust.tar.xz" | sha256sum -c -; \
    python -c "import sys, tarfile; tarfile.open(sys.argv[1]).extractall(sys.argv[2], filter='data')" \
        /tmp/rust.tar.xz /tmp/rust; \
    "/tmp/rust/${name}/install.sh" --prefix=/opt/rust --disable-ldconfig \
        --components="rustc,cargo,rust-std-${arch}-unknown-linux-gnu,rustfmt-preview,clippy-preview"; \
    rm -rf /tmp/rust /tmp/rust.tar.xz; \
    for tool in cargo rustc rustdoc rustfmt cargo-clippy clippy-driver cargo-fmt; do \
        ln -s "/opt/rust/bin/${tool}" "/usr/local/bin/${tool}"; \
    done

RUN apt-get update \
    && apt-get install --yes --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir claude-agent-sdk==0.2.189 \
    && chmod 0711 /usr/local/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
    && useradd --uid 1000 --create-home --shell /bin/sh sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

USER sandbox
WORKDIR /work
