ARG RELAY_BASE_REGISTRY=public.ecr.aws/docker/library
FROM ${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN apt-get update \
    && apt-get install --yes --no-install-recommends gcc g++ make libc6-dev git pandoc \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir pytest==9.2.0 claude-agent-sdk==0.2.189 \
    && chmod 0711 /usr/local/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
    && useradd --uid 1000 --create-home --shell /bin/sh sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

COPY relay_doc.py /usr/local/bin/relay-doc
COPY relay_doc_text.py /usr/local/bin/relay_doc_text.py
RUN chmod 0755 /usr/local/bin/relay-doc \
    && chmod 0644 /usr/local/bin/relay_doc_text.py

USER sandbox
WORKDIR /work
