FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

COPY pytest-requirements.txt uv-requirements.txt /opt/relay/

RUN pip download --no-cache-dir --only-binary :all: --no-deps --require-hashes \
        -r /opt/relay/pytest-requirements.txt -d /opt/relay/wheels \
    && pip install --no-cache-dir --no-index --find-links /opt/relay/wheels --require-hashes \
        -r /opt/relay/pytest-requirements.txt \
    && pip install --no-cache-dir --require-hashes -r /opt/relay/uv-requirements.txt \
    && pip install --no-cache-dir claude-agent-sdk==0.2.189 \
    && useradd --uid 1000 --create-home --shell /bin/sh sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

USER sandbox
WORKDIR /work
