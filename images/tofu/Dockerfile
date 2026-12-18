ARG RELAY_BASE_REGISTRY=public.ecr.aws/docker/library
FROM ${RELAY_BASE_REGISTRY}/python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
        amd64) \
            tofu_arch=amd64; tofu_sum=a1a6709a90d0e83a8ad8108df9a1aeec7e9d33127670e5a4ccbe244125a79e44; \
            tl_arch=amd64; tl_sum=22be11cadc25cd02401e94c0ccc91aa63467debb8485c2a755d98f4c0a9d1e2e; \
            aws_arch=amd64; aws_sum=cdd433fdbc0929e7b9f9709dd9e72237fdfe1fc235674445c284b1e4b94a5c26; \
            tv_arch=64bit; tv_sum=c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6 ;; \
        arm64) \
            tofu_arch=arm64; tofu_sum=f161e2190a1b1c743748bc73acb2a0d9f139e01334d10fbf5213ced0cf7484aa; \
            tl_arch=arm64; tl_sum=1105a0a5ddee7cdac7957a3475571a946b839192ea1bc0c722c6c4686001067e; \
            aws_arch=arm64; aws_sum=9be425f8a8e32b118b03a6f368d381aa8b9bebece5e4f9bb7d028e96ca9e0ee2; \
            tv_arch=ARM64; tv_sum=fd74c0251b136a68532f1cdbe38c3a52c2da1b4f11b0b81f643babfbc36ca595 ;; \
        *) echo "no tofu tools are pinned for this architecture" >&2; exit 1 ;; \
    esac; \
    get() { \
        python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" "$1" "/tmp/tofu/$3"; \
        echo "$2  /tmp/tofu/$3" | sha256sum -c -; \
    }; \
    untar() { \
        python -c "import sys, tarfile; tarfile.open(sys.argv[1]).extractall(sys.argv[2], filter='data')" "/tmp/tofu/$1" "/tmp/tofu/$2"; \
    }; \
    unzip() { \
        python -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "/tmp/tofu/$1" "/tmp/tofu/$2"; \
    }; \
    mkdir -p /tmp/tofu/tofu /tmp/tofu/tl /tmp/tofu/aws /tmp/tofu/tv; \
    get "https://github.com/opentofu/opentofu/releases/download/v1.13.11/tofu_1.13.11_linux_${tofu_arch}.tar.gz" "$tofu_sum" tofu.tar.gz; \
    get "https://github.com/terraform-linters/tflint/releases/download/v0.66.0/tflint_linux_${tl_arch}.zip" "$tl_sum" tflint.zip; \
    get "https://github.com/terraform-linters/tflint-ruleset-aws/releases/download/v0.50.0/tflint-ruleset-aws_linux_${aws_arch}.zip" "$aws_sum" aws.zip; \
    get "https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_Linux-${tv_arch}.tar.gz" "$tv_sum" trivy.tar.gz; \
    untar tofu.tar.gz tofu; \
    unzip tflint.zip tl; \
    unzip aws.zip aws; \
    untar trivy.tar.gz tv; \
    install -m 0755 /tmp/tofu/tofu/tofu /tmp/tofu/tl/tflint /tmp/tofu/tv/trivy /usr/local/bin/; \
    plugins=/usr/local/share/tflint/plugins/github.com/terraform-linters/tflint-ruleset-aws/0.50.0; \
    mkdir -p "$plugins"; \
    install -m 0755 /tmp/tofu/aws/tflint-ruleset-aws "$plugins/"; \
    rm -rf /tmp/tofu

COPY tofu.tfrc /usr/local/etc/tofu.tfrc

RUN pip install --no-cache-dir claude-agent-sdk==0.2.189 \
    && chmod 0711 /usr/local/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
    && useradd --uid 1000 --create-home --shell /bin/sh sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

USER sandbox
WORKDIR /work
