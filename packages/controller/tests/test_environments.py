import hashlib
import json
import re
import shutil
from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml

from relay_controller.container import DockerSandbox
from relay_controller.dockerio import DOCKERFILE, IMAGES, image_tag
from relay_controller.environments import (
    ENVIRONMENTS,
    Sandboxes,
    UnknownEnvironmentError,
    environment,
    names_in,
    read_build_args,
)
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.environments import ENVIRONMENT_NAMES, environment_problem
from relay_domain.manifest import RunManifest


def test_shell_project_keeps_the_python_image_and_its_limits() -> None:
    shell = environment("shell@project")
    assert shell.image_dir == IMAGES / "python"
    assert (shell.memory, shell.tmp_size, shell.home_size) == ("2g", "512m", "256m")


def test_the_lean_environment_has_its_own_image_and_a_memory_limit_that_fits_mathlib() -> None:
    lean = environment("lean@4.36.0")
    assert lean.image_dir == IMAGES / "lean"
    assert (lean.image_dir / "Dockerfile").is_file()
    assert lean.image_name.startswith("relay-lean-")
    assert int(lean.memory.removesuffix("g")) >= 5


def test_an_unknown_environment_is_refused_by_name() -> None:
    with pytest.raises(UnknownEnvironmentError, match="no environment named rust@project"):
        environment("rust@project")


def test_every_environment_names_a_directory_with_a_dockerfile() -> None:
    assert all((item.image_dir / "Dockerfile").is_file() for item in ENVIRONMENTS.values())


def test_the_python_tag_is_still_the_hash_of_its_dockerfile_and_the_files_it_copies() -> None:
    digest = hashlib.sha256(DOCKERFILE.read_bytes())
    for name in ("pytest-requirements.txt", "uv-requirements.txt"):
        digest.update(name.encode())
        digest.update((DOCKERFILE.parent / name).read_bytes())
    assert image_tag() == f"relay-python:{digest.hexdigest()[:16]}"


def test_a_stray_file_beside_the_dockerfile_leaves_the_tag_alone(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    before = image_tag(tmp_path / "Dockerfile", "relay-x")
    (tmp_path / "notes.txt").write_text("not part of the build\n")
    assert image_tag(tmp_path / "Dockerfile", "relay-x") == before


def test_a_file_the_build_copies_in_changes_the_tag(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM scratch\nCOPY tool /opt/tool\n")
    (tmp_path / "tool").mkdir()
    (tmp_path / "tool" / "run.py").write_text("print(1)\n")
    before = image_tag(tmp_path / "Dockerfile", "relay-x")
    (tmp_path / "tool" / "run.py").write_text("print(2)\n")
    assert image_tag(tmp_path / "Dockerfile", "relay-x") != before


def test_a_file_copied_from_another_stage_is_not_read_from_the_directory(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM scratch\nCOPY --from=fetch /opt/a /opt/a\n")
    assert image_tag(tmp_path / "Dockerfile", "relay-x").startswith("relay-x:")


def test_the_lean_image_tag_follows_the_files_it_copies_in(tmp_path: Path) -> None:
    source = IMAGES / "lean"
    copy = tmp_path / "lean"
    shutil.copytree(source, copy, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    tag = image_tag(copy / "Dockerfile", "relay-lean-sandbox")
    assert tag == image_tag(source / "Dockerfile", "relay-lean-sandbox")
    (copy / "relay-lean" / "stray.pyc").write_bytes(b"\0")
    (copy / "relay-lean" / "__pycache__").mkdir()
    (copy / "relay-lean" / "__pycache__" / "driver.cpython-312.pyc").write_bytes(b"\1")
    assert image_tag(copy / "Dockerfile", "relay-lean-sandbox") == tag
    for changed in ("relay-lean/driver.py", "relay-lean/Export.lean", "project/digest.py"):
        before = (copy / changed).read_bytes()
        (copy / changed).write_bytes(before + b"\n")
        assert image_tag(copy / "Dockerfile", "relay-lean-sandbox") != tag, changed
        (copy / changed).write_bytes(before)


def test_the_table_names_exactly_the_environments_a_handoff_may_name() -> None:
    assert set(ENVIRONMENTS) == set(ENVIRONMENT_NAMES)


def test_a_falsy_default_sandbox_is_kept_and_never_replaced_by_a_build() -> None:
    def build(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        raise AssertionError("an image was built")

    boxes = Sandboxes(None, build)
    assert boxes.get("shell@project") is None
    boxes.ready(["shell@project"])


def test_the_lean_environment_gives_the_agent_the_same_home_as_the_shell_one() -> None:
    assert environment("lean@4.36.0").home_size == environment("shell@project").home_size


def test_the_lean_verify_scratch_is_a_memory_backed_tmp_of_three_gigabytes() -> None:
    assert environment("lean@4.36.0").tmp_size == "3g"
    assert environment("lean@4.36.0").memory == "5g"


def test_the_environments_of_a_run_include_those_of_its_checks() -> None:
    run, checks = load_run()
    shelled = run.model_copy(
        update={
            "tasks": tuple(t.model_copy(update={"environment": "shell@project"}) for t in run.tasks)
        }
    )
    assert {check.environment for check in checks.checks} == {"lean@4.36.0"}
    assert names_in(shelled, checks) == {"shell@project", "lean@4.36.0"}


def test_the_lean_image_installs_what_the_python_image_installs() -> None:
    def install(path: Path) -> str:
        found = re.search(r"pip install[^\n]*", path.read_text())
        assert found
        return found.group(0)

    assert install(IMAGES / "lean" / "Dockerfile") == install(IMAGES / "python" / "Dockerfile")


def test_the_generic_environment_has_its_own_image_and_the_shell_limits() -> None:
    generic = environment("generic@1")
    assert generic.image_dir == IMAGES / "generic"
    assert (generic.memory, generic.tmp_size, generic.home_size) == ("2g", "512m", "256m")
    assert dict(generic.env) == {}
    assert environment_problem("generic@1", "task t") is None
    assert environment_problem("generic@1", "task t", lean=True) == (
        "task t needs a Lean environment, not generic@1"
    )


def test_the_generic_image_pins_what_the_python_image_pins() -> None:
    def lines(name: str, *patterns: str) -> list[str]:
        text = (IMAGES / name / "Dockerfile").read_text()
        return [found.group(0) for p in patterns for found in re.finditer(p, text, re.MULTILINE)]

    same = (r"^FROM [^\n]*", r"pip install[^\n]*", r"useradd[^\n]*", r"^USER .*", r"^WORKDIR .*")
    assert lines("generic", *same) == lines("python", *same)


def test_the_generic_image_installs_its_tools_in_one_layer_and_drops_the_lists() -> None:
    text = (IMAGES / "generic" / "Dockerfile").read_text()
    assert text.count("apt-get install") == 1
    assert "rm -rf /var/lib/apt/lists/*" in text
    assert "COPY relay_doc.py /usr/local/bin/relay-doc" in text


def test_the_go_environment_has_its_own_image_and_makes_go_offline_and_confined() -> None:
    go = environment("go@1.27")
    assert go.image_dir == IMAGES / "go"
    assert (go.memory, go.tmp_size, go.home_size) == ("3g", "1g", "256m")
    assert dict(go.env) == {
        "GOFLAGS": "-mod=vendor",
        "GOPROXY": "off",
        "GOTOOLCHAIN": "local",
        "CGO_ENABLED": "0",
        "GOCACHE": "/tmp/go-build",
        "GOPATH": "/home/sandbox/go",
        "GOTMPDIR": "/tmp",
        "XDG_CONFIG_HOME": "/usr/local/etc",
    }
    assert environment_problem("go@1.27", "task t") is None
    assert environment_problem("go@1.27", "task t", lean=True) == (
        "task t needs a Lean environment, not go@1.27"
    )


def test_the_go_image_pins_what_the_python_image_pins() -> None:
    def lines(name: str, *patterns: str) -> list[str]:
        text = (IMAGES / name / "Dockerfile").read_text()
        return [found.group(0) for p in patterns for found in re.finditer(p, text, re.MULTILINE)]

    same = (r"^FROM [^\n]*", r"claude-agent-sdk==[0-9.]+", r"useradd[^\n]*", r"^USER .*")
    assert lines("go", *same) == lines("python", *same)
    assert lines("go", r"^WORKDIR .*") == lines("python", r"^WORKDIR .*")


def test_the_go_image_fetches_one_release_by_exact_url_and_checks_a_hash_for_each_architecture() -> (
    None
):
    text = (IMAGES / "go" / "Dockerfile").read_text()
    sums = dict(re.findall(r"(amd64|arm64)\) arch=\w+; sum=([0-9a-f]{64}) ;;", text))
    assert sorted(sums) == ["amd64", "arm64"]
    assert sums["amd64"] != sums["arm64"]
    assert text.count("https://") == 1
    assert 'https://dl.google.com/go/go1.27.4.linux-${arch}.tar.gz"' in text
    assert 'echo "${sum}  /tmp/go.tar.gz" | sha256sum -c -' in text
    assert text.count("apt-get") == 0
    assert "Go 1.27.4" in environment("go@1.27").note


def test_the_rust_environment_has_its_own_image_and_limits_that_fit_a_cold_build() -> None:
    rust = environment("rust@1.100")
    assert rust.image_dir == IMAGES / "rust"
    assert (rust.memory, rust.tmp_size, rust.home_size) == ("3g", "1g", "256m")
    assert rust.build_seconds == environment("go@1.27").build_seconds == 1800
    assert dict(rust.env) == {
        "CARGO_HOME": "/home/sandbox/.cargo",
        "CARGO_NET_OFFLINE": "true",
        "CARGO_TARGET_DIR": "/tmp/target",
        "CARGO_INCREMENTAL": "0",
        "CARGO_BUILD_JOBS": "2",
    }
    assert environment_problem("rust@1.100", "task t") is None
    assert environment_problem("rust@1.100", "task t", lean=True) == (
        "task t needs a Lean environment, not rust@1.100"
    )


def test_the_rust_image_pins_what_the_python_image_pins() -> None:
    def lines(name: str, *patterns: str) -> list[str]:
        text = (IMAGES / name / "Dockerfile").read_text()
        return [found.group(0) for p in patterns for found in re.finditer(p, text, re.MULTILINE)]

    same = (r"^FROM [^\n]*", r"claude-agent-sdk==[0-9.]+", r"useradd[^\n]*", r"^USER .*")
    assert lines("rust", *same) == lines("python", *same)
    assert lines("rust", r"^WORKDIR .*") == lines("python", r"^WORKDIR .*")


def test_the_rust_image_fetches_one_release_by_exact_url_and_checks_a_hash_for_each_architecture() -> (
    None
):
    text = (IMAGES / "rust" / "Dockerfile").read_text()
    sums = dict(re.findall(r"(amd64|arm64)\) arch=\w+; sum=([0-9a-f]{64}) ;;", text))
    assert sorted(sums) == ["amd64", "arm64"]
    assert sums["amd64"] != sums["arm64"]
    assert text.count("https://") == 1
    assert 'name="rust-1.100.1-${arch}-unknown-linux-gnu"' in text
    assert '"https://static.rust-lang.org/dist/${name}.tar.xz"' in text
    assert 'echo "${sum}  /tmp/rust.tar.xz" | sha256sum -c -' in text
    assert "rm -rf /tmp/rust /tmp/rust.tar.xz" in text
    assert "rustc,cargo,rust-std-${arch}-unknown-linux-gnu,rustfmt-preview,clippy-preview" in text
    assert "apt-get install --yes --no-install-recommends gcc libc6-dev" in text
    assert "Rust 1.100.1" in environment("rust@1.100").note


def test_the_ops_environment_has_its_own_image_and_the_limits_of_a_script_check() -> None:
    ops = environment("ops@1")
    assert ops.image_dir == IMAGES / "ops"
    assert (ops.memory, ops.tmp_size, ops.home_size) == ("2g", "512m", "256m")
    assert dict(ops.env) == {"NO_COLOR": "1", "ZIZMOR_OFFLINE": "true"}
    assert environment_problem("ops@1", "task t") is None
    assert environment_problem("ops@1", "task t", lean=True) == (
        "task t needs a Lean environment, not ops@1"
    )


def test_the_ops_image_pins_what_the_python_image_pins() -> None:
    def lines(name: str, *patterns: str) -> list[str]:
        text = (IMAGES / name / "Dockerfile").read_text()
        return [found.group(0) for p in patterns for found in re.finditer(p, text, re.MULTILINE)]

    same = (r"^FROM [^\n]*", r"claude-agent-sdk==[0-9.]+", r"useradd[^\n]*", r"^USER .*")
    assert lines("ops", *same) == lines("python", *same)
    assert lines("ops", r"^WORKDIR .*") == lines("python", r"^WORKDIR .*")


def test_the_ops_image_fetches_each_tool_by_exact_url_and_checks_a_hash_for_it() -> None:
    text = (IMAGES / "ops" / "Dockerfile").read_text()
    urls = re.findall(r'get "(https://[^"]+)" "\$(\w+)"', text)
    assert [url.split("/")[3] + "/" + url.split("/")[4] for url, _ in urls] == [
        "koalaman/shellcheck",
        "mvdan/sh",
        "rhysd/actionlint",
        "zizmorcore/zizmor",
        "bats-core/bats-core",
    ]
    assert text.count("https://") == len(urls)
    for pin in ("v0.12.0", "v3.15.0", "1.7.12", "v1.33.1", "v1.14.0"):
        assert any(pin in url for url, _ in urls), pin
    for _, name in urls:
        sums = re.findall(rf"{name}=([0-9a-f]{{64}})", text)
        assert len(sums) == (1 if name == "bats_sum" else 2), name
        assert len(set(sums)) == len(sums), name
    assert 'echo "$2  /tmp/ops/$3" | sha256sum -c -' in text
    assert "curl" not in text
    assert not re.search(r"\|\s*(?:ba)?sh\b", text)
    assert "apt-get" not in text
    assert "rm -rf /tmp/ops" in text
    ops = environment("ops@1").note
    for version in ("0.12.0", "3.15.0", "1.14.0", "1.7.12", "1.33.1"):
        assert version in ops


def test_the_tofu_environment_has_its_own_image_and_reaches_no_registry() -> None:
    tofu = environment("tofu@1")
    assert tofu.image_dir == IMAGES / "tofu"
    assert (tofu.memory, tofu.tmp_size, tofu.home_size) == ("2g", "512m", "256m")
    assert tofu.env["TF_CLI_CONFIG_FILE"] == "/usr/local/etc/tofu.tfrc"
    assert tofu.env["TF_DATA_DIR"].startswith("/tmp/")
    assert tofu.env["TRIVY_SKIP_CHECK_UPDATE"] == "true"
    assert environment_problem("tofu@1", "task t") is None
    assert environment_problem("tofu@1", "task t", lean=True) == (
        "task t needs a Lean environment, not tofu@1"
    )
    rc = (IMAGES / "tofu" / "tofu.tfrc").read_text()
    assert 'path = "/work/.tofu-mirror"' in rc
    assert 'exclude = ["*/*/*"]' in rc


def test_the_tofu_image_pins_what_the_python_image_pins() -> None:
    def lines(name: str, *patterns: str) -> list[str]:
        text = (IMAGES / name / "Dockerfile").read_text()
        return [found.group(0) for p in patterns for found in re.finditer(p, text, re.MULTILINE)]

    same = (r"^FROM [^\n]*", r"claude-agent-sdk==[0-9.]+", r"useradd[^\n]*", r"^USER .*")
    assert lines("tofu", *same) == lines("python", *same)
    assert lines("tofu", r"^WORKDIR .*") == lines("python", r"^WORKDIR .*")


def test_the_tofu_image_fetches_each_tool_by_exact_url_and_checks_a_hash_for_it() -> None:
    text = (IMAGES / "tofu" / "Dockerfile").read_text()
    urls = re.findall(r'get "(https://[^"]+)" "\$(\w+)"', text)
    assert [url.split("/")[3] + "/" + url.split("/")[4] for url, _ in urls] == [
        "opentofu/opentofu",
        "terraform-linters/tflint",
        "terraform-linters/tflint-ruleset-aws",
        "aquasecurity/trivy",
    ]
    assert text.count("https://") == len(urls)
    for pin in ("v1.13.11", "v0.66.0", "v0.50.0", "v0.77.0"):
        assert any(f"/download/{pin}/" in url for url, _ in urls), pin
    for _, name in urls:
        sums = re.findall(rf"{name}=([0-9a-f]{{64}})", text)
        assert len(sums) == 2, name
        assert len(set(sums)) == 2, name
    assert 'echo "$2  /tmp/tofu/$3" | sha256sum -c -' in text
    assert "curl" not in text
    assert not re.search(r"\|\s*(?:ba)?sh\b", text)
    assert "apt-get" not in text
    assert "rm -rf /tmp/tofu" in text
    note = environment("tofu@1").note
    for version in ("1.13.11", "0.66.0", "0.50.0", "0.77.0"):
        assert version in note


def test_the_generic_tag_follows_relay_doc(tmp_path: Path) -> None:
    copy = tmp_path / "generic"
    shutil.copytree(IMAGES / "generic", copy, ignore=shutil.ignore_patterns("__pycache__"))
    tag = image_tag(copy / "Dockerfile", "relay-generic")
    assert tag == image_tag(IMAGES / "generic" / "Dockerfile", "relay-generic")
    (copy / "relay_doc.py").write_bytes((copy / "relay_doc.py").read_bytes() + b"\n")
    assert image_tag(copy / "Dockerfile", "relay-generic") != tag


def test_sandboxes_use_the_default_for_shell_and_build_each_other_image_once() -> None:
    default = DockerSandbox("relay-python:test")
    built: list[tuple[Path, str, float]] = []

    def build(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        built.append((dockerfile, name, seconds))
        return f"{name}:fake"

    boxes = Sandboxes(default, build)
    assert boxes.get("shell@project") is default
    lean = boxes.get("lean@4.36.0")
    assert boxes.get("lean@4.36.0") is lean
    assert built == [(IMAGES / "lean" / "Dockerfile", "relay-lean-sandbox", 3 * 3600)]
    assert lean is not default


def test_ready_builds_every_named_environment_and_refuses_an_unknown_one() -> None:
    built: list[str] = []

    def build(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        built.append(name)
        return name

    boxes = Sandboxes(build=build)
    boxes.ready(["lean@4.36.0", "shell@project", "lean@4.36.0"])
    assert built == ["relay-lean-sandbox", "relay-python"]
    with pytest.raises(UnknownEnvironmentError):
        boxes.ready(["nope@1"])


def load_run() -> tuple[RunManifest, AcceptanceManifest]:
    handoff = IMAGES.parent / "fixtures" / "handoffs" / "lean-proof"
    run = RunManifest.model_validate(yaml.safe_load((handoff / "run.yaml").read_text()))
    checks = AcceptanceManifest.model_validate(
        json.loads((handoff / "acceptance.json").read_text())
    )
    return run, checks


def test_the_one_set_of_unmountable_characters_is_the_domains() -> None:
    from relay_controller import container, sandbox_net
    from relay_domain import acceptance

    assert frozenset(',"\n\r') == acceptance.UNMOUNTABLE
    assert vars(container)["UNMOUNTABLE"] is acceptance.UNMOUNTABLE
    assert vars(sandbox_net)["UNMOUNTABLE"] is acceptance.UNMOUNTABLE


CONTROL = re.compile(r"[\x00-\x1f\x7f]")
SIZE = re.compile(r"(\d+)([mg])")


def human(size: str) -> str:
    amount, unit = SIZE.fullmatch(size).groups()  # type: ignore[union-attr]
    return f"{amount} {unit.upper()}B"


@pytest.mark.parametrize("name", ENVIRONMENT_NAMES)
def test_every_environment_has_a_short_one_paragraph_note_without_control_characters(
    name: str,
) -> None:
    note = environment(name).note
    assert note.strip() == note
    assert 40 <= len(note.split()) <= 160
    assert not CONTROL.search(note)
    assert note.isprintable()


@pytest.mark.parametrize("name", ENVIRONMENT_NAMES)
def test_a_note_states_the_limits_and_variables_the_table_declares(name: str) -> None:
    spec = environment(name)
    note = spec.note
    for size in (spec.tmp_size, spec.home_size):
        assert f"({human(size)})" in note or f" {human(size)}" in note
    assert f"is limited to {human(spec.memory)}." in note
    for variable in spec.env:
        assert variable in note


def test_the_notes_say_where_the_tools_are_and_are_not() -> None:
    shell = environment("shell@project").note
    generic = environment("generic@1").note
    lean = environment("lean@4.36.0").note
    go = environment("go@1.27").note
    rust = environment("rust@1.100").note
    assert "cargo build" in rust
    assert "Python 3.12" in rust
    assert "cargo test" in rust
    assert "dependencies must already be in the vendor directory" in rust
    assert "target goes in /tmp/target" in rust
    assert "building into target/ in the tree throws the whole attempt away" in rust
    assert "pytest" not in rust
    assert "go build ./..." in go
    assert "go test ./..." in go
    assert "dependencies must already be in vendor/" in go
    assert "pytest" not in go
    ops = environment("ops@1").note
    assert "shellcheck" in ops
    assert "impostor-commit, ref-confusion" in ops
    assert ".yml and .yaml" in ops
    assert "finds none without a .git" in ops
    assert "pytest" not in ops
    tofu = environment("tofu@1").note
    assert "tofu init -backend=false -input=false" in tofu
    assert ".tofu-mirror" in tofu
    assert "no credentials" in tofu.lower() or "No credentials" in tofu
    assert "pytest" not in tofu
    assert "relay-doc" in generic
    assert "relay-doc" not in shell + lean
    assert "--to html or latex" in generic
    assert "lake is not on PATH" in lean
    assert "lean -DautoImplicit=false FILE" in lean
    assert "lean" not in shell.lower()
    assert "scratch repository in /tmp" in generic
    assert "throws the whole attempt away" in generic
    assert "scratch repository" not in shell + lean
    for note in (shell, generic, lean):
        assert "start empty and are discarded when the attempt ends" in note
        assert "counting what you put in /tmp and home" in note
        assert "where your task allows" in note


BASE_LINE = re.compile(r"^ARG BASE_IMAGE\nFROM \$\{BASE_IMAGE\}", re.MULTILINE)


def test_every_image_makes_the_bundled_cli_unreadable_to_the_sandbox_user() -> None:
    dockerfiles = sorted(IMAGES.glob("*/Dockerfile"))
    assert len(dockerfiles) >= 6
    bases = {spec.image_dir / "Dockerfile": spec.base for spec in ENVIRONMENTS.values()}
    for dockerfile in dockerfiles:
        while BASE_LINE.search(dockerfile.read_text()):
            dockerfile = environment(bases[dockerfile]).image_dir / "Dockerfile"
        text = dockerfile.read_text()
        assert re.search(r"chmod 0711 [^\n]*_bundled", text), dockerfile
        assert text.index("chmod 0711") < text.index("USER sandbox"), dockerfile


def test_build_args_skip_blank_lines_and_comments(tmp_path: Path) -> None:
    (tmp_path / "build-args").write_text("# pinned\n\nA=1\n  # indented\nB=x=y\n")
    assert read_build_args(tmp_path) == {"A": "1", "B": "x=y"}


def test_a_bad_build_args_line_is_refused_with_the_file_and_the_line(tmp_path: Path) -> None:
    (tmp_path / "build-args").write_text("A=1\nnot a pair\n")
    with pytest.raises(ValueError, match=r"build-args.*'not a pair'"):
        read_build_args(tmp_path)


def copied_images(tmp_path: Path) -> Path:
    images = tmp_path / "images"
    for name in ("node", "node-browser"):
        shutil.copytree(IMAGES / name, images / name)
    return images


def test_the_browser_image_tag_changes_with_the_node_dockerfile_it_starts_from(
    tmp_path: Path,
) -> None:
    images = copied_images(tmp_path)
    browser, plain = environment("node@26-browser"), environment("node@26")
    before = browser.tag_in(images), plain.tag_in(images)
    assert browser.build_args["BASE_IMAGE"] == plain.tag
    (images / "node" / "Dockerfile").write_text(
        (images / "node" / "Dockerfile").read_text() + "\nRUN true\n"
    )
    after = browser.tag_in(images), plain.tag_in(images)
    assert after[0] != before[0]
    assert after[1] != before[1]


def test_the_browser_image_tag_changes_with_its_own_dockerfile_and_leaves_node_alone(
    tmp_path: Path,
) -> None:
    images = copied_images(tmp_path)
    browser, plain = environment("node@26-browser"), environment("node@26")
    before = browser.tag_in(images), plain.tag_in(images)
    (images / "node-browser" / "Dockerfile").write_text(
        (images / "node-browser" / "Dockerfile").read_text() + "\nRUN true\n"
    )
    assert browser.tag_in(images) != before[0]
    assert plain.tag_in(images) == before[1]


def test_the_sandbox_of_the_browser_environment_builds_the_node_image_first() -> None:
    built: list[tuple[str, dict[str, str]]] = []

    def build(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        built.append((name, dict(args)))
        return f"{name}:fake"

    Sandboxes(build=build).get("node@26-browser")
    assert [name for name, _ in built] == ["relay-node", "relay-node-browser"]
    assert built[1][1] == {"BASE_IMAGE": environment("node@26").tag}


def test_asking_for_node_and_the_browser_environment_builds_the_base_once() -> None:
    built: list[str] = []

    def build(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        built.append(name)
        return f"{name}:fake"

    sandboxes = Sandboxes(build=build)
    sandboxes.get("node@26")
    sandboxes.get("node@26-browser")
    assert built == ["relay-node", "relay-node-browser"]


def test_the_base_registry_is_passed_to_a_build_only_when_its_dockerfile_declares_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay_controller import dockerio

    calls: list[tuple[str, ...]] = []

    def fake(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(dockerio, "docker", fake)
    monkeypatch.setenv("RELAY_BASE_REGISTRY", "docker.io/library")
    declares, derived = tmp_path / "a", tmp_path / "b"
    for directory, text in (
        (declares, "ARG RELAY_BASE_REGISTRY=x\nFROM ${RELAY_BASE_REGISTRY}/y\n"),
        (derived, "ARG BASE_IMAGE\nFROM ${BASE_IMAGE}\n"),
    ):
        directory.mkdir()
        (directory / "Dockerfile").write_text(text)
        dockerio.build_image(directory / "Dockerfile", "relay-x", 60)
    builds = [call for call in calls if call[0] == "build"]
    assert "--build-arg=RELAY_BASE_REGISTRY" in builds[0]
    assert "--build-arg=RELAY_BASE_REGISTRY" not in builds[1]


def test_an_environment_may_not_declare_the_variable_that_loads_the_pytest_plugin() -> None:
    from dataclasses import replace

    shell = environment("shell@project")
    with pytest.raises(ValueError, match="PYTEST_ADDOPTS"):
        replace(shell, env={"PYTEST_ADDOPTS": "-q"})
    with pytest.raises(ValueError, match="PYTHONPATH"):
        replace(shell, env={"PYTHONPATH": "/x"})
