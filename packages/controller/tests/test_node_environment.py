"""The node@26 table entry and its image, tied to what the Dockerfile and the note say."""

import re

import pytest

from relay_controller.dockerio import IMAGES
from relay_controller.environments import ENVIRONMENTS, NODE_SETUP, environment
from relay_domain.environments import ENVIRONMENT_NAMES, environment_problem


def dockerfile(name: str) -> str:
    return (IMAGES / name / "Dockerfile").read_text()


def test_the_node_environment_has_its_own_image_and_the_default_limits() -> None:
    node = environment("node@26")
    assert node.image_dir == IMAGES / "node"
    assert node.image_name == "relay-node"
    assert (node.memory, node.tmp_size, node.home_size) == ("2g", "512m", "256m")
    assert node.build_seconds == 1800
    assert node.setup_seconds == 600
    assert dict(node.env) == {
        "CI": "1",
        "NO_COLOR": "1",
        "NODE_OPTIONS": "--max-old-space-size=1024",
        "NPM_CONFIG_CACHE": "/tmp/npm-cache",
        "NPM_CONFIG_OFFLINE": "true",
        "NPM_CONFIG_IGNORE_SCRIPTS": "true",
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        "NPM_CONFIG_FUND": "false",
        "NPM_CONFIG_AUDIT": "false",
    }
    assert "node@26" in ENVIRONMENT_NAMES
    assert environment_problem("node@26", "task t") is None
    assert environment_problem("node@26", "task t", lean=True) == (
        "task t needs a Lean environment, not node@26"
    )


def test_only_the_two_node_environments_have_a_setup_and_paths_to_discard() -> None:
    with_setup = {name: spec for name, spec in ENVIRONMENTS.items() if spec.setup}
    assert list(with_setup) == ["node@26", "node@26-browser"]
    for name, spec in ENVIRONMENTS.items():
        if name not in with_setup:
            assert (spec.setup, spec.setup_reads, spec.discard) == ((), (), ())
    for name in with_setup:
        assert environment(name).discard == ("**/node_modules/**",)
    plain, browser = environment("node@26"), environment("node@26-browser")
    assert (browser.setup, browser.setup_reads, browser.env) == (
        plain.setup,
        plain.setup_reads,
        plain.env,
    )


def test_the_setup_installs_from_the_committed_cache_offline_and_without_install_scripts() -> None:
    script = NODE_SETUP[2]
    assert NODE_SETUP[:2] == ("sh", "-c")
    assert script.startswith("[ -f package-lock.json ] || [ -f npm-shrinkwrap.json ] || exit 0;")
    assert 'cp -R .npm-cache "$NPM_CONFIG_CACHE"' in script
    assert script.endswith("npm ci --offline --ignore-scripts")
    assert environment("node@26").env["NPM_CONFIG_CACHE"] == "/tmp/npm-cache"


def test_what_the_setup_reads_covers_every_file_npm_ci_takes_its_input_from() -> None:
    reads = environment("node@26").setup_reads
    assert set(reads) == {
        "**/package.json",
        "**/package-lock.json",
        "**/npm-shrinkwrap.json",
        "**/.npmrc",
        ".npm-cache/**",
    }


def test_the_node_image_pins_what_the_python_image_pins() -> None:
    def lines(name: str, *patterns: str) -> list[str]:
        text = dockerfile(name)
        return [found.group(0) for p in patterns for found in re.finditer(p, text, re.MULTILINE)]

    same = (r"^FROM [^\n]*", r"claude-agent-sdk==[0-9.]+", r"useradd[^\n]*", r"^USER .*")
    assert lines("node", *same) == lines("python", *same)
    assert lines("node", r"^WORKDIR .*") == lines("python", r"^WORKDIR .*")


def test_the_node_image_checks_a_hash_for_each_architecture_before_it_extracts() -> None:
    text = dockerfile("node")
    sums = dict(re.findall(r"(amd64|arm64)\) arch=\w+; sum=([0-9a-f]{64}) ;;", text))
    assert sorted(sums) == ["amd64", "arm64"]
    assert sums["amd64"] != sums["arm64"]
    assert "amd64) arch=x64;" in text
    assert "arm64) arch=arm64;" in text
    assert text.count("https://") == 1
    assert 'name="node-v26.14.0-linux-${arch}"' in text
    assert '"https://nodejs.org/dist/v26.14.0/${name}.tar.xz"' in text
    checked = text.index('echo "${sum}  /tmp/node.tar.xz" | sha256sum -c -')
    assert checked < text.index("extractall")
    assert text.index("rm /tmp/node.tar.xz") > text.index("extractall")
    run = text[text.index("RUN set -eu") : text.index("RUN pip install")]
    assert "sha256sum -c" in run
    assert "rm /tmp/node.tar.xz" in run


def test_the_node_image_links_the_three_tools_and_carries_what_node_needs_to_start() -> None:
    text = dockerfile("node")
    assert "for tool in node npm npx; do" in text
    assert 'ln -s "/opt/node/bin/${tool}" "/usr/local/bin/${tool}"' in text
    assert "apt-get install --yes --no-install-recommends libatomic1" in text
    assert "rm -rf /opt/node/include /opt/node/share" in text


NOTE = environment("node@26").note


def test_the_note_names_the_version_the_image_installs() -> None:
    assert "Node 26.14.0" in NOTE
    assert "node-v26.14.0-linux" in dockerfile("node")


def test_the_note_names_the_setup_the_table_runs() -> None:
    assert "npm ci --offline --ignore-scripts" in NOTE
    assert NODE_SETUP[2].endswith("npm ci --offline --ignore-scripts")
    assert ".npm-cache" in NOTE
    assert "package-lock.json" in NOTE
    assert "before your attempt and before each check" in NOTE
    assert "so no install script has run" in NOTE


def test_the_note_says_node_modules_is_discarded_and_may_not_be_committed() -> None:
    assert "node_modules is discarded when the attempt ends, and committing it is refused" in NOTE
    assert environment("node@26").discard == ("**/node_modules/**",)


def test_the_note_says_what_is_and_is_not_in_the_sandbox() -> None:
    assert "there is no compiler, make, git or pandoc" in NOTE
    assert "There is no network" in NOTE
    assert "pytest" not in NOTE
    assert "tsc" not in NOTE


@pytest.mark.parametrize("variable", sorted(environment("node@26").env))
def test_the_note_names_each_variable_the_table_sets(variable: str) -> None:
    assert variable in NOTE
