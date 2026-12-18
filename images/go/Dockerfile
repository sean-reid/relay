ARG RELAY_BASE_REGISTRY=public.ecr.aws/docker/library
FROM ${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
        amd64) arch=amd64; sum=7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840 ;; \
        arm64) arch=arm64; sum=3392582988a273a87ab5043ee1b2c9c17a2c3c00580bf9326c47a2e0aaaeac92 ;; \
        *) echo "no Go release is pinned for this architecture" >&2; exit 1 ;; \
    esac; \
    python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" \
        "https://dl.google.com/go/go1.27.4.linux-${arch}.tar.gz" /tmp/go.tar.gz; \
    echo "${sum}  /tmp/go.tar.gz" | sha256sum -c -; \
    tar -C /usr/local -xzf /tmp/go.tar.gz; \
    rm /tmp/go.tar.gz; \
    ln -s /usr/local/go/bin/go /usr/local/bin/go; \
    ln -s /usr/local/go/bin/gofmt /usr/local/bin/gofmt

RUN XDG_CONFIG_HOME=/usr/local/etc go telemetry off

RUN pip install --no-cache-dir claude-agent-sdk==0.2.189 \
    && chmod 0711 /usr/local/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
    && useradd --uid 1000 --create-home --shell /bin/sh sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

USER sandbox
WORKDIR /work
