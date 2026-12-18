ARG RELAY_BASE_REGISTRY=public.ecr.aws/docker/library
FROM ${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
        amd64) \
            sc_arch=x86_64; sc_sum=28827970d4166f58329182a0593f506ea54b40e34f18414ff43392baff9dc754; \
            fmt_arch=amd64; fmt_sum=f2492d84c0608cccadabf7b1f94f0b669352f17c5d19ecac5f1418b6835f5e41; \
            al_arch=amd64; al_sum=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8; \
            zz_arch=x86_64; zz_sum=3e6a301c7a820a2501915f5a9de8c0486da82bdec7965f068477538a98743d43 ;; \
        arm64) \
            sc_arch=aarch64; sc_sum=ce1d8583a588c1065afc6808ee2d80746d463228323281e625300b3c5df35491; \
            fmt_arch=arm64; fmt_sum=80d76b688845a088c186a33842ab92678de473535e8c4a52a8777d0c69bd435a; \
            al_arch=arm64; al_sum=325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6; \
            zz_arch=aarch64; zz_sum=aa487c792a7cbbe86e4f8dccd3b66de33b3b51813c090aaa0842d7ea08a3fc35 ;; \
        *) echo "no ops tools are pinned for this architecture" >&2; exit 1 ;; \
    esac; \
    bats_sum=bb537b70b15b732f6d8827dd6578e3d8ce166636ce1f18ea9a074184fcce9177; \
    get() { \
        python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" "$1" "/tmp/ops/$3"; \
        echo "$2  /tmp/ops/$3" | sha256sum -c -; \
    }; \
    unpack() { \
        python -c "import sys, tarfile; tarfile.open(sys.argv[1]).extractall(sys.argv[2], filter='data')" "/tmp/ops/$1" "/tmp/ops/$2"; \
    }; \
    mkdir -p /tmp/ops/sc /tmp/ops/al /tmp/ops/zz /tmp/ops/bats; \
    get "https://github.com/koalaman/shellcheck/releases/download/v0.12.0/shellcheck-v0.12.0.linux.${sc_arch}.tar.xz" "$sc_sum" shellcheck.tar.xz; \
    get "https://github.com/mvdan/sh/releases/download/v3.15.0/shfmt_v3.15.0_linux_${fmt_arch}" "$fmt_sum" shfmt; \
    get "https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_${al_arch}.tar.gz" "$al_sum" actionlint.tar.gz; \
    get "https://github.com/zizmorcore/zizmor/releases/download/v1.33.1/zizmor-${zz_arch}-unknown-linux-gnu.tar.gz" "$zz_sum" zizmor.tar.gz; \
    # GitHub tag archives are not byte-stable, so the bats sum can need refreshing.
    get "https://github.com/bats-core/bats-core/archive/refs/tags/v1.14.0.tar.gz" "$bats_sum" bats.tar.gz; \
    unpack shellcheck.tar.xz sc; \
    unpack actionlint.tar.gz al; \
    unpack zizmor.tar.gz zz; \
    unpack bats.tar.gz bats; \
    install -m 0755 /tmp/ops/sc/shellcheck-v0.12.0/shellcheck /tmp/ops/shfmt /tmp/ops/al/actionlint /usr/local/bin/; \
    install -m 0755 "$(find /tmp/ops/zz -type f -name zizmor)" /usr/local/bin/zizmor; \
    /tmp/ops/bats/bats-core-1.14.0/install.sh /usr/local; \
    rm -rf /tmp/ops

RUN pip install --no-cache-dir claude-agent-sdk==0.2.189 \
    && chmod 0711 /usr/local/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
    && useradd --uid 1000 --create-home --shell /bin/sh sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

USER sandbox
WORKDIR /work
