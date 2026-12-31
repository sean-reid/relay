"""The environments a task or check names: each selects a sandbox image and its limits."""

import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from relay_controller.container import (
    MAX_BYTES,
    MAX_ENTRIES,
    DockerSandbox,
    build_image,
    check_variables,
    image_tag,
)
from relay_controller.deps_types import Installed
from relay_controller.dockerio import IMAGES, docker
from relay_controller.sandbox_memory import MemoryUnreadableError, limit_now, shown
from relay_controller.sandbox_tree import Limits
from relay_controller.scratch_watch import allowance
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.manifest import RunManifest

LEAN_OUTPUT_BYTES = 2 << 30
BASE_ARG = "BASE_IMAGE"


def tree_limits(max_bytes: int) -> str:
    """The sentence that tells a worker how much it may add to the tree."""
    running = allowance(Limits(max_bytes, MAX_ENTRIES))
    return (
        f" Adding more than {_amount(max_bytes)} or {MAX_ENTRIES:,} entries to the tree throws "
        "the whole attempt away. A container that adds more than "
        f"{_amount(running.max_bytes)} of disk or {running.max_entries:,} files and directories "
        "to the tree while it runs is stopped."
    )


def _amount(size: int) -> str:
    return f"{size >> 30} GB" if size % (1 << 30) == 0 else f"{size >> 20} MB"


class UnknownEnvironmentError(ValueError):
    pass


def read_build_args(directory: Path) -> dict[str, str]:
    """The KEY=VALUE lines of the directory's build-args file."""
    path = directory / "build-args"
    args: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not key:
            raise ValueError(f"{path} has a line that is not KEY=VALUE: {line!r}")
        args[key] = value
    return args


@dataclass(frozen=True)
class Environment:
    image_dir: Path
    image_name: str
    memory: str
    tmp_size: str
    home_size: str
    cpus: int = 1
    max_output_bytes: int = MAX_BYTES
    build_seconds: int = 1800
    env: Mapping[str, str] = field(default_factory=dict)
    note: str = ""
    setup: tuple[str, ...] = ()
    setup_reads: tuple[str, ...] = ()
    setup_seconds: int = 600
    discard: tuple[str, ...] = ()
    args_dir: Path | None = None
    base: str = ""

    def __post_init__(self) -> None:
        check_variables(self.env)
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))

    @property
    def repository(self) -> str:
        """The name of the registry repository and the parameter that hold this image."""
        return (self.args_dir or self.image_dir).name

    @property
    def build_args(self) -> Mapping[str, str]:
        return self.args_in(self.image_dir.parent)

    def args_in(self, images: Path) -> dict[str, str]:
        """The build arguments for the files under `images`: the args file, and the tag of the
        base environment's image when this image starts from one."""
        args = read_build_args(images / self.args_dir.name) if self.args_dir else {}
        if self.base:
            args[BASE_ARG] = ENVIRONMENTS[self.base].tag_in(images)
        return args

    @property
    def tag(self) -> str:
        """The tag this environment's image has on this machine."""
        return self.tag_in(self.image_dir.parent)

    def tag_in(self, images: Path) -> str:
        """The tag this environment's image has for the files under `images`."""
        return image_tag(
            images / self.image_dir.name / "Dockerfile", self.image_name, self.args_in(images)
        )


def declare(name: str, *args: Any, **options: Any) -> Environment:
    """An environment for the table, a refusal of its variables naming `name`."""
    try:
        return Environment(*args, **options)
    except ValueError as error:
        raise ValueError(f"the environment {name} is wrong: {error}") from None


SHELL_NOTE = (
    "You have Python 3.12 and pytest on PATH, and the standard library. There is no compiler, "
    "make, git or pandoc on PATH. There is no network, and nothing can be installed or "
    "fetched. The root filesystem is read-only. You can write in the tree, where your task "
    "allows, and in /tmp (512 MB) and /home/sandbox (256 MB), which start empty and are "
    "discarded when the attempt ends. Memory, counting what you put in /tmp and home, is "
    "limited to 2 GB. The tree has no .git."
) + tree_limits(MAX_BYTES)

GENERIC_NOTE = (
    "You have Python 3.12, pytest, gcc, g++, make, git and pandoc on PATH, and relay-doc for "
    "Markdown: sections (required headings exist), words (the minimum counts prose words, the maximum every visible word), links "
    "(relative links resolve), claims (quoted claims are in their source files) and build "
    "(pandoc converts without warnings; give --to html or latex). There is no network, and "
    "nothing can be installed or fetched. The root filesystem is read-only. You can write in "
    "the tree, where your task allows, and in /tmp (512 MB) and /home/sandbox (256 MB), which "
    "start empty and are discarded when the attempt ends. Memory, counting what you put in "
    "/tmp and home, is limited to 2 GB. The tree has no .git. Use git only on a scratch "
    "repository in /tmp: a .git created in the tree throws the whole attempt away."
) + tree_limits(MAX_BYTES)

GO_NOTE = (
    "Go 1.27.4 and Python 3.12 are on PATH. Build with go build ./... and test with go test "
    "./...; cgo is off, and there is no C compiler, make, git or pandoc. There is no network, "
    "and nothing can be installed or fetched: dependencies must already be in vendor/, and a "
    "missing one fails the build. GOFLAGS=-mod=vendor, GOPROXY=off, GOTOOLCHAIN=local, "
    "CGO_ENABLED=0, GOCACHE, GOPATH, GOTMPDIR and XDG_CONFIG_HOME are set; leave them alone. The "
    "root filesystem is read-only. You can write in the tree, where your task allows, and in "
    "/tmp (1 GB) and /home/sandbox (256 MB), which start empty and are discarded when the "
    "attempt ends; the build cache goes in /tmp. Memory, counting what you put in /tmp and "
    "home, is limited to 3 GB. The tree has no .git."
) + tree_limits(MAX_BYTES)

RUST_NOTE = (
    "Rust 1.100.1 (cargo, clippy, rustfmt), cc and Python 3.12 are on PATH; "
    "there is no make, git or pandoc. Use cargo build and cargo test. No "
    "network, and nothing can be installed or fetched: dependencies must already be in "
    "the vendor directory the repository's .cargo/config.toml names. A crate whose build "
    "script needs a system library, pkg-config, cmake or a download fails. CARGO_HOME, "
    "CARGO_NET_OFFLINE, "
    "CARGO_TARGET_DIR, CARGO_INCREMENTAL and CARGO_BUILD_JOBS are set; leave them alone. The "
    "root filesystem is read-only. You can write in the tree, where your task allows, and in "
    "/tmp (1 GB) and /home/sandbox (256 MB), which start empty and are discarded when the "
    "attempt ends; target goes in /tmp/target, and building into target/ in the tree throws the "
    "whole attempt away. Memory, counting /tmp and home, is limited to 3 GB. "
    "The tree has no .git."
) + tree_limits(MAX_BYTES)

NODE_NOTE = (
    "Node 26.14.0 (node, npm, npx) and Python 3.12 are on PATH; there is no compiler, make, git "
    "or pandoc. With a package-lock.json and a committed .npm-cache, npm ci --offline "
    "--ignore-scripts installs node_modules from it before your attempt and before each check, "
    "so no install script has run; without a cache the lock's packages are installed beforehand. "
    "node_modules is discarded when the attempt ends, and committing it is refused. There is no "
    "network. CI, NO_COLOR, NODE_OPTIONS, NPM_CONFIG_CACHE, NPM_CONFIG_OFFLINE, "
    "NPM_CONFIG_IGNORE_SCRIPTS, NPM_CONFIG_UPDATE_NOTIFIER, NPM_CONFIG_FUND and NPM_CONFIG_AUDIT "
    "are set; leave them alone. The root filesystem is read-only. You can write in the tree, "
    "where your task allows, and in /tmp (512 MB) and /home/sandbox (256 MB), which start empty "
    "and are discarded when the attempt ends. Memory, counting what you put in /tmp and home, is "
    "limited to 2 GB. The tree has no .git."
) + tree_limits(MAX_BYTES)

NODE_ENV = {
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

NODE_SETUP_READS = (
    "**/package.json",
    "**/package-lock.json",
    "**/npm-shrinkwrap.json",
    "**/.npmrc",
    ".npm-cache/**",
)

NODE_BROWSER_NOTE = (
    "Node 26.14.0 (node, npm, npx) and Python 3.12 are on PATH, and Chromium for Playwright "
    "is installed (PLAYWRIGHT_BROWSERS_PATH); there is no Firefox, WebKit, compiler, make, git "
    "or pandoc. The lock's packages are installed beforehand, so no install script has run. "
    "Start the app on localhost and run npx playwright test; its report is read, so leave the "
    "reporter alone. There is no network. CI, NO_COLOR, NODE_OPTIONS, NPM_CONFIG_CACHE, "
    "NPM_CONFIG_OFFLINE, NPM_CONFIG_IGNORE_SCRIPTS, NPM_CONFIG_UPDATE_NOTIFIER, NPM_CONFIG_FUND "
    "and NPM_CONFIG_AUDIT are set; leave them alone. The root filesystem is read-only. You can "
    "write in the tree, where your task allows, and in /tmp (512 MB) and /home/sandbox (256 MB), "
    "which start empty and are discarded when the attempt ends. Memory, counting what you put "
    "in /tmp and home, is limited to 3 GB. The tree has no .git."
) + tree_limits(MAX_BYTES)

NODE_SETUP = (
    "sh",
    "-c",
    "[ -f package-lock.json ] || [ -f npm-shrinkwrap.json ] || exit 0; "
    '[ -d .npm-cache ] || { echo "a lockfile is committed without .npm-cache" >&2; exit 1; }; '
    'cp -R .npm-cache "$NPM_CONFIG_CACHE" && npm ci --offline --ignore-scripts',
)

LEAN_TOOLS = (
    "lake is not on PATH. Test code with relay-lean-test FILE...: FILE has import RelayTest, open "
    'RelayTest and test "name" := body (IO), or test "name" in MetaM := body; expect and '
    "expectEq throw. A file that exits early, has no test, or forges a pass fails. "
    "Python 3.12 and pytest are on PATH; there is no C compiler, make, git, pandoc or "
    "network. The root filesystem is read-only. You can write in the tree, where your task "
    "allows, and in /tmp (3 GB) and /home/sandbox (256 MB), which start empty and are discarded "
    "when the attempt ends. Memory, counting what you put in /tmp and home, is limited to 5 GB. "
    "The tree has no .git."
) + tree_limits(LEAN_OUTPUT_BYTES)

LEAN_NOTE = (
    "Lean 4.36.0 with Mathlib. lean knows where Mathlib is: compile a file with lean "
    "-DautoImplicit=false FILE, or relay-lean-compile FILE for project imports. " + LEAN_TOOLS
)

LEAN_CORE_NOTE = (
    "Lean 4.37.0 with no Mathlib: only core Lean and LeanExport import. Compile "
    "a file with lean -DautoImplicit=false FILE, or relay-lean-compile FILE for project "
    "imports. " + LEAN_TOOLS
)

OPS_NOTE = (
    "bash, coreutils, shellcheck 0.12.0, shfmt 3.15.0, bats 1.14.0, actionlint 1.7.12, zizmor "
    "1.33.1 and Python 3.12 are on PATH; there is no compiler, make, git or pandoc. Give "
    "actionlint the workflow files by name, .yml and .yaml, as it finds none without a .git. "
    "zizmor runs "
    "offline, so its impostor-commit, ref-confusion, known-vulnerable-actions, "
    "stale-action-refs and ref-version-mismatch audits do not run. There is no network, and "
    "nothing can be installed or fetched. NO_COLOR and ZIZMOR_OFFLINE are set; leave them "
    "alone. The root filesystem is read-only. You can write in the tree, where your task "
    "allows, and in /tmp (512 MB) and /home/sandbox (256 MB), which start empty and are "
    "discarded when the attempt ends. Memory, counting what you put in /tmp and home, is "
    "limited to 2 GB. The tree has no .git."
) + tree_limits(MAX_BYTES)

TOFU_NOTE = (
    "OpenTofu 1.13.11, tflint 0.66.0 (aws ruleset 0.50.0), trivy 0.77.0 and Python 3.12 are "
    "on PATH; no compiler, make, git or pandoc. Run tofu init -backend=false -input=false "
    "first, and use mock_provider in tofu test. No network, no credentials: nothing is planned "
    "or applied. You cannot add providers; they come from the mirror built from "
    ".terraform.lock.hcl or a committed .tofu-mirror, and any other fails init. NO_COLOR, "
    "TF_CLI_CONFIG_FILE, TF_DATA_DIR, TF_INPUT, TF_IN_AUTOMATION, TF_CLI_ARGS_init, "
    "TF_CLI_ARGS_validate, TF_CLI_ARGS_test, TFLINT_PLUGIN_DIR, TRIVY_CACHE_DIR, "
    "TRIVY_SKIP_CHECK_UPDATE and TRIVY_SKIP_VERSION_CHECK are set; leave them alone. The root "
    "filesystem is read-only. Write in the tree where your task allows, and in /tmp (512 MB) "
    "and /home/sandbox (256 MB), discarded with the attempt. Memory is limited to 2 GB. The "
    "tree has no .git."
) + tree_limits(MAX_BYTES)

ENVIRONMENTS: dict[str, Environment] = {
    "shell@project": declare(
        "shell@project", IMAGES / "python", "relay-python", "2g", "512m", "256m", note=SHELL_NOTE
    ),
    "generic@1": declare(
        "generic@1", IMAGES / "generic", "relay-generic", "2g", "512m", "256m", note=GENERIC_NOTE
    ),
    "go@1.27": declare(
        "go@1.27",
        IMAGES / "go",
        "relay-go",
        "3g",
        "1g",
        "256m",
        cpus=2,
        env={
            "GOFLAGS": "-mod=vendor",
            "GOPROXY": "off",
            "GOTOOLCHAIN": "local",
            "CGO_ENABLED": "0",
            "GOCACHE": "/tmp/go-build",
            "GOPATH": "/home/sandbox/go",
            "GOTMPDIR": "/tmp",
            "XDG_CONFIG_HOME": "/usr/local/etc",
        },
        note=GO_NOTE,
    ),
    "rust@1.100": declare(
        "rust@1.100",
        IMAGES / "rust",
        "relay-rust",
        "3g",
        "1g",
        "256m",
        cpus=2,
        env={
            "CARGO_HOME": "/home/sandbox/.cargo",
            "CARGO_NET_OFFLINE": "true",
            "CARGO_TARGET_DIR": "/tmp/target",
            "CARGO_INCREMENTAL": "0",
            "CARGO_BUILD_JOBS": "2",
        },
        note=RUST_NOTE,
    ),
    "node@26": declare(
        "node@26",
        IMAGES / "node",
        "relay-node",
        "2g",
        "512m",
        "256m",
        env=NODE_ENV,
        note=NODE_NOTE,
        setup=NODE_SETUP,
        setup_reads=NODE_SETUP_READS,
        discard=("**/node_modules/**",),
    ),
    "node@26-browser": declare(
        "node@26-browser",
        IMAGES / "node-browser",
        "relay-node-browser",
        "3g",
        "512m",
        "256m",
        cpus=2,
        env=NODE_ENV,
        note=NODE_BROWSER_NOTE,
        setup=NODE_SETUP,
        setup_reads=NODE_SETUP_READS,
        discard=("**/node_modules/**",),
        base="node@26",
    ),
    "ops@1": declare(
        "ops@1",
        IMAGES / "ops",
        "relay-ops",
        "2g",
        "512m",
        "256m",
        env={"NO_COLOR": "1", "ZIZMOR_OFFLINE": "true"},
        note=OPS_NOTE,
    ),
    "tofu@1": declare(
        "tofu@1",
        IMAGES / "tofu",
        "relay-tofu",
        "2g",
        "512m",
        "256m",
        env={
            "NO_COLOR": "1",
            "TF_CLI_CONFIG_FILE": "/usr/local/etc/tofu.tfrc",
            "TF_DATA_DIR": "/tmp/tofu-data",
            "TF_INPUT": "0",
            "TF_IN_AUTOMATION": "1",
            "TF_CLI_ARGS_init": "-no-color",
            "TF_CLI_ARGS_validate": "-no-color",
            "TF_CLI_ARGS_test": "-no-color",
            "TFLINT_PLUGIN_DIR": "/usr/local/share/tflint/plugins",
            "TRIVY_CACHE_DIR": "/tmp/trivy",
            "TRIVY_SKIP_CHECK_UPDATE": "true",
            "TRIVY_SKIP_VERSION_CHECK": "true",
        },
        note=TOFU_NOTE,
    ),
    "lean@4.36.0": declare(
        "lean@4.36.0",
        IMAGES / "lean",
        "relay-lean-sandbox",
        "5g",
        "3g",
        "256m",
        cpus=1,
        max_output_bytes=LEAN_OUTPUT_BYTES,
        build_seconds=3 * 3600,
        note=LEAN_NOTE,
    ),
    "lean@4.37.0": declare(
        "lean@4.37.0",
        IMAGES / "lean",
        "relay-lean-core-sandbox",
        "5g",
        "3g",
        "256m",
        cpus=1,
        max_output_bytes=LEAN_OUTPUT_BYTES,
        note=LEAN_CORE_NOTE,
        args_dir=IMAGES / "lean-core",
    ),
}


def environment(name: str) -> Environment:
    try:
        return ENVIRONMENTS[name]
    except KeyError:
        raise UnknownEnvironmentError(f"there is no environment named {name}") from None


FIGURE = re.compile(r"limited to \d+ GB")


def note_of(name: str, installed: Installed | None = None) -> str:
    """What the worker is told about environment `name`, or nothing for a name not in the table.
    With dependencies installed, the note of their ecosystem, which says what is there. The
    memory it names is what a container gets on this machine."""
    spec = ENVIRONMENTS.get(name)
    note = installed.ecosystem.note.format(count=installed.count) if installed is not None else ""
    if installed is None:
        note = spec.note if spec else ""
    if spec is None:
        return note
    if installed is not None:
        note += tree_limits(spec.max_output_bytes)
    try:
        limit = limit_now(spec.memory, docker)
    except MemoryUnreadableError:
        return note
    if not limit.lowered:
        return note
    given, found = FIGURE.subn(f"limited to {shown(limit.applied)} here", note, count=1)
    if not found:
        raise ValueError(f"the note of environment {name} has no memory figure to replace")
    return given


_UNSET: Any = object()


class Sandboxes:
    """One sandbox per environment. `shell@project` runs in `default` when one is given, even
    a default that is falsy; every other environment's image is built the first time it is
    asked for."""

    def __init__(
        self,
        default: Any = _UNSET,
        build: Callable[[Path, str, float, Mapping[str, str]], str] = build_image,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        self._built: dict[str, Any] = {} if default is _UNSET else {"shell@project": default}
        self._build = build
        self._labels = labels
        self._guard = threading.Lock()
        self._building: dict[str, threading.Lock] = {}

    def get(self, name: str) -> DockerSandbox:
        if name in self._built:
            return self._built[name]  # type: ignore[no-any-return]
        with self._guard:
            building = self._building.setdefault(name, threading.Lock())
        with building:
            self._build_once(name)
        return self._built[name]  # type: ignore[no-any-return]

    def _build_once(self, name: str) -> None:
        if name not in self._built:
            spec = environment(name)
            if spec.base:
                self.get(spec.base)
            tag = self._build(
                spec.image_dir / "Dockerfile", spec.image_name, spec.build_seconds, spec.build_args
            )
            self._built[name] = DockerSandbox(
                tag,
                memory=spec.memory,
                cpus=spec.cpus,
                tmp_size=spec.tmp_size,
                home_size=spec.home_size,
                max_bytes=spec.max_output_bytes,
                labels=self._labels,
                variables=spec.env,
                setup=spec.setup,
                setup_seconds=spec.setup_seconds,
                discard=spec.discard,
            )

    def bound(self, installed: Mapping[str, Installed]) -> "Sandboxes":
        """These sandboxes with `installed` mounted where it names an environment."""
        return BoundSandboxes(self, installed) if installed else self

    def ready(self, names: Iterable[str]) -> None:
        """Build the image of each environment now, so a run does not stop to build one."""
        for name in sorted(set(names)):
            self.get(name)


class BoundSandboxes(Sandboxes):
    """The sandboxes of `base`, each environment with the install `installed` names for it."""

    def __init__(self, base: Sandboxes, installed: Mapping[str, Installed]) -> None:
        for name, found in installed.items():
            if name not in found.ecosystem.environments:
                raise ValueError(
                    f"the {found.ecosystem.name} install is for "
                    f"{', '.join(sorted(found.ecosystem.environments))}, not for {name}"
                )
        self._base = base
        self._installed = dict(installed)

    def get(self, name: str) -> DockerSandbox:
        sandbox = self._base.get(name)
        found = self._installed.get(name)
        return sandbox if found is None else sandbox.with_dependencies(found)

    def bound(self, installed: Mapping[str, Installed]) -> "BoundSandboxes":
        return BoundSandboxes(self._base, installed)


def container_sandboxes(
    labels: Mapping[str, str] | None = None,
    build: Callable[[Path, str, float, Mapping[str, str]], str] = build_image,
) -> Sandboxes:
    """The sandboxes the worker and `prove` both run checks in: each environment's own spec
    and limits, its image built through `build` the first time it is asked for, `labels` on
    every container."""
    return Sandboxes(labels=labels, build=build)


def names_in(manifest: RunManifest, acceptance: AcceptanceManifest) -> set[str]:
    """Every environment the tasks and the checks of a run name."""
    return {task.environment for task in manifest.tasks} | {
        check.environment for check in acceptance.checks
    }


def sandbox_of(sandboxes: Any, name: str) -> Any:
    """The sandbox for environment `name`: one of `sandboxes` if it is a set of them, else the
    single sandbox given."""
    return sandboxes.get(name) if isinstance(sandboxes, Sandboxes) else sandboxes
