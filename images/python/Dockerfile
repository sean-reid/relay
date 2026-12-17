ARG RELAY_BASE_REGISTRY=public.ecr.aws/docker/library
FROM ${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN pip install --no-cache-dir pytest==9.2.0 claude-agent-sdk==0.2.189 \
    && chmod 0711 /usr/local/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
    && useradd --uid 1000 --create-home --shell /bin/sh sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

COPY pytest-requirements.txt uv-requirements.txt /opt/relay/

RUN pip --no-cache-dir download --only-binary :all: --no-deps --require-hashes \
        -r /opt/relay/pytest-requirements.txt -d /opt/relay/wheels \
    && pip --no-cache-dir install --require-hashes -r /opt/relay/uv-requirements.txt

USER sandbox
WORKDIR /work
