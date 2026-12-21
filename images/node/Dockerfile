ARG RELAY_BASE_REGISTRY=public.ecr.aws/docker/library
FROM ${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN apt-get update \
    && apt-get install --yes --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*

ARG BROWSER=
RUN if [ -n "$BROWSER" ]; then \
        apt-get update \
        && apt-get install --yes --no-install-recommends \
            fonts-liberation fonts-noto-color-emoji libasound2t64 libatk-bridge2.0-0t64 \
            libatk1.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 \
            libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 \
            libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2 \
        && rm -rf /var/lib/apt/lists/*; \
    fi

RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
        amd64) arch=x64; sum=9d71dc178e15eb59247e7acfc863b1ad501d0c8feffbec81ff775d43cfb0e8f1 ;; \
        arm64) arch=arm64; sum=99064162db575e6a4cf77a6c34ea278b41d535808078766ec6ebd833915e872b ;; \
        *) echo "no Node release is pinned for this architecture" >&2; exit 1 ;; \
    esac; \
    name="node-v26.14.0-linux-${arch}"; \
    python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" \
        "https://nodejs.org/dist/v26.14.0/${name}.tar.xz" /tmp/node.tar.xz; \
    echo "${sum}  /tmp/node.tar.xz" | sha256sum -c -; \
    python -c "import sys, tarfile; tarfile.open(sys.argv[1]).extractall(sys.argv[2], filter='data')" \
        /tmp/node.tar.xz /opt; \
    rm /tmp/node.tar.xz; \
    mv "/opt/${name}" /opt/node; \
    rm -rf /opt/node/include /opt/node/share /opt/node/CHANGELOG.md /opt/node/README.md \
        /opt/node/LICENSE; \
    for tool in node npm npx; do \
        ln -s "/opt/node/bin/${tool}" "/usr/local/bin/${tool}"; \
    done

RUN pip install --no-cache-dir claude-agent-sdk==0.2.189 \
    && chmod 0711 /usr/local/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
    && useradd --uid 1000 --create-home --shell /bin/sh sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

USER sandbox
WORKDIR /work
