"""relay: prepare, submit, and follow unattended runs."""

import getpass
import json
import os
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import typer

from relay_cli import sentences, skill
from relay_cli.attempt_command import attempts
from relay_cli.carry import CarryFrom
from relay_cli.config import ENV_FILE_FLAG_META_KEY, ENV_FILE_META_KEY
from relay_cli.control import cancel, pause, resume, status_notes, store_pause
from relay_cli.estimate import asker, next_step
from relay_cli.estimate import estimate as estimate_handoff
from relay_cli.handoff_notes import NotesFrom
from relay_cli.hints import hint
from relay_cli.init import initialize
from relay_cli.login_commands import AuthDirOption, login, logout, whoami
from relay_cli.notes import notes
from relay_cli.notify import notify
from relay_cli.options import (
    RunArgument,
    StoreOption,
    absolute,
    flagged,
    prepare_command,
    require_direct_store,
)
from relay_cli.prepare import prepare as prepare_bundle
from relay_cli.publishable import UNKNOWN, publishable
from relay_cli.questions import answer, questions
from relay_cli.remote import ApiClient, spend_history
from relay_cli.remote import detail as remote_detail
from relay_cli.remote import report as remote_report
from relay_cli.remote import runs as remote_runs
from relay_cli.remote_commands import ApiUrlOption, client_for, destination, refused, run_line
from relay_cli.remote_questions import request_publish
from relay_cli.remote_submit import submit as remote_submit
from relay_cli.review import build as build_review
from relay_cli.review_text import render as render_review
from relay_cli.scope import read_handoff
from relay_cli.scope import scope as scope_handoff
from relay_cli.submit import GateError, SubmitError
from relay_cli.submit import submit as submit_bundle
from relay_domain.commandline import relay_command
from relay_domain.estimate import ASK_RUNS, SpentHistory
from relay_domain.events import Actor, ActorKind, StaleVersionError
from relay_domain.loading import explain
from relay_domain.states import RunState
from relay_publish.appconfig import app_configured
from relay_publish.publish import GitHubCli, PublishError, refuse_option_like
from relay_publish.publish import publish as publish_run
from relay_publish.requested import AppConfigError, publish_as_app, publish_requested
from relay_store import report as reports
from relay_store.backend import Backend, file_backend, open_backend, selects_cloud
from relay_store.errors import DamagedRecordError, IdempotencyConflictError, StoreError
from relay_store.gitio import GitError
from relay_store.history import spent_history
from relay_store.local import default_root
from relay_store.records import LIST_LIMIT_MAX, resolve


class Identity(StrEnum):
    APP = "app"
    OWNER = "owner"


FromRunOption = Annotated[
    str | None,
    typer.Option(
        "--from-run",
        help="Run to carry passing tasks from: its accepted tasks whose fingerprint is unchanged "
        "and whose commit applies onto this source are not run again.",
    ),
]

app = typer.Typer(
    no_args_is_help=True, add_completion=False, help=__doc__, pretty_exceptions_show_locals=False
)


@app.callback()
def root_options(
    context: typer.Context,
    env_file: Annotated[
        Path | None,
        typer.Option(
            "--env-file",
            envvar="RELAY_ENV_FILE",
            help="File of KEY=value settings read when the environment lacks them. "
            "Defaults to ~/.relay/env.",
        ),
    ] = None,
) -> None:
    context.meta[ENV_FILE_META_KEY] = env_file
    context.meta[ENV_FILE_FLAG_META_KEY] = flagged(context, "env_file")
    if context.invoked_subcommand != "skill":
        for warning in skill.stale(Path.cwd(), Path.home()):
            typer.echo(warning, err=True)


app.add_typer(attempts, name="attempt")
app.add_typer(notify, name="notify")
app.command()(login)
app.command()(logout)
app.command()(whoami)
app.command()(questions)
app.command()(answer)
app.command()(hint)
app.command()(pause)
app.command()(resume)
app.command()(cancel)
app.command()(notes)


@app.command("init")
def init_handoff(
    spec: Annotated[Path, typer.Argument(help="YAML file stating the tasks, checks and brief.")],
    out: Annotated[Path, typer.Option(help="Directory to write the handoff into.")],
    repo: Annotated[Path, typer.Option(help="Checkout the handoff refers to.")] = Path(),
    force: Annotated[
        bool,
        typer.Option(help="Write into a directory that is not empty, replacing only init's files."),
    ] = False,
) -> None:
    """Write a handoff directory from a spec. Reads the checkout, writes only into --out.

    A check outside a Go, Rust, TypeScript, shell, tofu or Lean task without protected_paths gets Python defaults
    when it holds out files, or when the commit has a root pyproject.toml, setup.py, setup.cfg,
    pytest.ini, .pytest.ini, pytest.toml, .pytest.toml or tox.ini, or any .py file. The defaults
    are tests/** when the commit has a tests directory, and in a Python commit, whether or not
    it has them: conftest.py, pytest.ini, .pytest.ini, pytest.toml and .pytest.toml at any depth;
    pyproject.toml, tox.ini and setup.cfg at the root and in each directory that has one, and in
    each directory a pytest argv names and each directory above it, and at any depth when the argv
    cannot be read (a cd, a $VARIABLE, a PYTEST variable, -p, -o python_files); for a pytest argv
    that names no path or a directory, or runs no pytest init can find, test_*.py and *_test.py
    files under it and the __init__.py a commit lacks beside or above a committed test file it
    collects; and uv.lock and requirements.txt at the root. init prints a warning for a task that
    may write one of them or has a writable path that could create one, and for a task that may
    write a module a --doctest-modules run imports. It refuses a task whose every writable path is
    covered by the defaults of a check that runs pytest; a check that runs none only warns. Give
    the check protected_paths to change that.

    dependencies: change on a code task is for one whose goal is to change the lock files: the
    default protected paths of its checks leave them out, so it may write them. The checks in
    that run still install the lock the commit has, so re-submit from the commit that lands the
    new one. init also warns before submit about what the install refuses: a git source in a
    uv.lock, requirements.txt, package-lock.json or go.mod, a Python package with no wheel, and a
    committed vendor/ or .npm-cache, which is used as it is instead of the lock, with its size.

    pull_title and pull_description are optional and give the pull request its title and its
    first paragraph. The title is one line, a Conventional Commit subject, at most 72
    characters. The description is at most 500 characters once its whitespace is collapsed.
    Neither may hold a credential. relay review shows both as the pull request will have
    them; without them the pull request names the tasks.

    source says where the work came from: a GitHub issue (a URL or OWNER/NAME#N) or a paper
    section (FILE.tex#LABEL). The pull request names it in a Source line. closes lists the issue
    numbers of this repository the pull request closes, each as a number or OWNER/NAME#N; an issue
    of another repository is refused. The pull request gets a "Closes #N" line for each when every
    task is in it and every check passed.

    answer_default_hours is off unless set. A question the owner has not answered that many
    hours after it was asked takes its default answer, where the worker or the controller named
    one, and the run goes on. Scope, budget and split-plan questions never take one.

    breaker is off unless set: breaker: {budget_usd: 1.20}. Once every check has passed, a model
    on the cheapest tier tries to break the result, and the pull request names what it tried and
    which breaks failed again when the controller ran them a second time. It is advice and never
    holds back a pull request. budget_usd is what it may spend, counted in the gross ceiling
    beside the escalation pool; unset, it is $0.40 for each task.

    carry maps a task to the earlier task it replaces, new name first (carry: {console: cli}), for
    relay prepare --from-run: a task is paired with the earlier one of the same id unless this
    names another.

    A documentation task with a document block (path, sections, word bounds, optionally a claims
    map and its sources) runs in generic@1 and gets one relay-doc check for each.

    A code task with language: go runs in go@1.27, and so do the listed checks it names. A
    check of such a task without protected_paths gets go.mod, go.sum, go.work, go.work.sum and
    vendor/** at any depth, whether or not the commit has them, and **/*_test.go and
    **/testdata/** when the commit has such files.

    A code task with language: rust runs in rust@1.100 the same way. A check of such a task
    without protected_paths gets Cargo.toml, Cargo.lock, .cargo/**, vendor/** and build.rs at any
    depth, whether or not the commit has them, and the tests/** and benches/** directories beside
    each Cargo.toml the commit has when they hold files. The committed manifests and cargo
    configs add the source directories they name, a build script under another name, and the
    directory of each proc-macro crate below the root. rust-toolchain files are not listed:
    the image has no rustup, so they change nothing.

    A code task with language: typescript runs in node@26 the same way. The packages of the
    commit's package-lock.json are installed before the run from the registry's tarballs, each
    checked against the lock's hash and with no install script run, so a package that needs one
    is named in a warning; a committed .npm-cache is used as it is with npm ci --offline
    --ignore-scripts. init warns when the commit has no package-lock.json. A check of such a task without
    protected_paths gets package.json, package-lock.json, npm-shrinkwrap.json, .npm-cache/**,
    .npmrc, tsconfig*.json and the vitest, vite, jest, mocha, playwright, babel and swc
    configuration files at any depth, and the test files, snapshots and fixture directories the
    commit has. A setupFiles or globalSetup target under another name, a tsconfig extends to a
    file the task may write, and __mocks__ are not covered: list them in protected_paths.
    node_modules is discarded when an attempt ends, and committing it is refused.

    language: typescript@26-browser runs in node@26-browser, the same environment with 3 GB of
    memory and Chromium for Playwright. The Chromium builds the locked playwright-core (1.63 or
    later) names are downloaded with the packages and checked against the hash of their first
    download. A playwright.config that has a Firefox or WebKit project is refused. A check that
    runs playwright test must be given the spec files by name to have its tests listed; each
    such check runs a second time with Playwright's JSON reporter, and one whose report is
    missing, cut short or does not show its tests fails.

    A code task with language: shell runs in ops@1 the same way, with bash, shellcheck, shfmt,
    bats, actionlint and zizmor, all offline. A check of such a task without protected_paths gets
    *.bats files, test/** directories, and the .shellcheckrc, .editorconfig, actionlint and
    zizmor configuration files at any depth, and .github/workflows/**, whether or not the commit
    has them, and **/tests/** when the commit has a tests directory. Inline shellcheck
    directives are not covered. actionlint finds no workflows without a .git, so give it the
    workflow files by name, and GitHub runs .yaml as well as .yml: sh -c 'actionlint
    .github/workflows/*.y*ml' covers both and fails only when there are none.
    zizmor runs offline, which drops its impostor-commit, ref-confusion, known-vulnerable-actions,
    stale-action-refs and ref-version-mismatch audits.

    A code task with language: tofu runs in tofu@1 the same way, with OpenTofu, tflint (the
    terraform and aws rulesets), and trivy, all offline: tofu fmt -check, tofu validate, tofu
    test with mock_provider, tflint and trivy config. Nothing is planned or
    applied, and no credentials exist. A check of such a task without protected_paths gets
    *.tftest.hcl and *.tofutest.hcl with their .json forms, tests/** directories, override
    and *_override files in .tf and .tofu, .tflint.hcl, trivy configuration and ignore files, .terraform.lock.hcl and .tofu-mirror/** at any depth,
    whether or not the commit has them. Inline tflint-ignore and trivy:ignore comments are not
    covered. Providers listed in .terraform.lock.hcl are downloaded before the run from
    registry.opentofu.org or registry.terraform.io, checked against the lock's h1 and zh
    hashes, and read from a filesystem mirror; a committed .tofu-mirror is used as it is
    instead. Run tofu init -backend=false -input=false first in the check.

    A code task with language: lean runs in lean@4.36.0 the same way, with Lean and Mathlib but no
    lake; language: lean@4.37.0 runs Lean 4.37.0 with no Mathlib, and a lean_proof task stays on
    lean@4.36.0. Tests are Lean files that import RelayTest and declare each test as test "name" :=
    body, or test "name" in MetaM := body for a metaprogram; the check is relay-lean-test
    FILE..., which compiles the project modules a file imports, runs its tests, and fails on a
    test that throws. A check of such a task without protected_paths gets *Test.lean and
    *Tests.lean files, test/** and tests/** directories, RelayTest.lean and RelayTest/**, lakefile.lean, lakefile.toml,
    lake-manifest.json and lean-toolchain at any depth, whether or not the commit has them.
    relay-lean-test appends tests that must fail to every file, so code that writes the report,
    redefines test or makes every comparison equal fails the check, as does a RelayTest constant,
    a macro for test or an instance for a type no project module defines in a source the task
    wrote. Code that recognises the real test names can still pass; hold out a check to rule
    that out. lean_proof tasks are unchanged.

    language: takes an optional version, language: rust@1.100, and plain language: rust is the
    current one; a version with no environment is refused and the ones relay has are named. init
    reads the pin of each task's environment at the commit and holds it to the sandbox's exact
    version. A lean-toolchain, a rust-toolchain or rust-toolchain.toml, or a go.mod go or
    toolchain line the sandbox does not run is refused, since the sandbox cannot fetch another
    toolchain. An engines.node in package.json or a requires-python in pyproject.toml it does not
    admit is a warning, the latter only for a task with no language whose check runs python or
    pytest; so is a pin init cannot parse.

    In every language a check runs the task's own code inside the test process, so code the
    task may write can end that process early or print what it likes; hold out a check whose
    result must not depend only on that process. A passed go test, cargo test, pytest,
    node --test or relay-lean-test check with no complete test report fails where no honest run
    ends without one: in Go when its protected_paths cover every _test.go file or when a
    package without a PASS has a TestMain in a file the task may write, and in node --test only
    when it names its test files. A protected TestMain that may skip its package also hides an
    init() in that package that exits 0, which the check cannot tell from the skip. Each task
    still lists its own checks; init derives none for it.

    A top-level escalate_to (small, standard or top) lets a code task on a cheaper tier move to
    that tier once its attempts run out; documentation tasks and tasks already on or above it
    never move, and prepare warns of each. It writes execution.escalation and a
    budget.escalation_model_usd pool, and init prints the ceiling with the pool.
    escalation_task_budget_usd defaults to the budget of a task on the escalate_to tier (small
    1.00, standard 3.00, top 12.00), escalation_max_attempts to 2, and escalation_pool_usd to
    the task budget times the code tasks on a cheaper tier than escalate_to.
    """
    spec, out, repo = absolute(spec), absolute(out), absolute(repo)
    if not spec.is_file():
        typer.echo(f"{spec} is not a file", err=True)
        raise typer.Exit(2)
    try:
        result = initialize(spec, out, repo, force)
    except OSError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    for warning in result.warnings:
        typer.echo(f"warning: {warning}", err=True)
    for problem in result.problems:
        typer.echo(f"problem: {problem}", err=True)
    if result.problems:
        raise typer.Exit(1)
    if result.ceiling:
        typer.echo(result.ceiling)
    typer.echo(f"wrote {out}; next: {prepare_command(out, repo)}")


@app.command()
def prepare(
    context: typer.Context,
    path: Annotated[Path, typer.Argument(help="Handoff directory holding run.yaml.")],
    repo: Annotated[Path, typer.Option(help="Checkout the handoff refers to.")] = Path(),
    include: Annotated[
        list[str] | None,
        typer.Option(
            help="Changed or untracked path to capture. Repeatable; a directory covers its files."
        ),
    ] = None,
    exclude: Annotated[
        list[str] | None,
        typer.Option(help="Changed path to leave out on purpose. Repeatable."),
    ] = None,
    owner_email: Annotated[
        list[str] | None,
        typer.Option(
            help="Address a checkpoint of uncommitted work may carry, as author and committer. "
            "Repeatable (default: $RELAY_OWNER_EMAIL, comma separated)."
        ),
    ] = None,
    from_run: FromRunOption = None,
    without_notes: Annotated[
        bool,
        typer.Option(
            "--without-notes",
            help="Go on when the repository's notes cannot be read, and record that none apply.",
        ),
    ] = False,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Validate and package a handoff. Nothing is submitted and nothing runs.

    --repo must be the top of a checkout whose origin is the repository run.yaml names; a
    different checkout is refused before anything is written.

    With --from-run RUN, reads that run in the store, or through the API when one is
    configured and no --store is given, and writes attachments/carry.json: the
    tasks RUN accepted whose fingerprint (goal, writable paths, checks and everything they
    depend on) is unchanged, whose commit is still stored and applies onto this source (read through
    the API, that is checked when the run starts), and whose dependencies are carried too. Those are accepted without running and the rest run;
    review lists both with the reason each task that runs does. run.yaml's carry map (new task:
    earlier task) pairs a renamed task with its earlier one.

    The repository's active notes are read from the same place and written to
    attachments/notes.json: inform notes go into every worker's brief, and a narrow note is one
    more protected path on every check.
    """
    path, repo = absolute(path), absolute(repo)
    if not (path / "run.yaml").is_file():
        typer.echo(f"{path} has no run.yaml", err=True)
        raise typer.Exit(2)
    try:
        owners = tuple(owner_email or os.environ.get("RELAY_OWNER_EMAIL", "").split(","))
        carry_from = None
        blocked = None
        try:
            client = client_for(context, store, api_url, auth_dir)
        except typer.Exit:
            if from_run is not None:
                raise
            client, blocked = None, "the API settings are incomplete"
        if from_run is not None:
            if client is None and selects_cloud(store):
                typer.echo(
                    "prepare --from-run reads the cloud through the API; set an API URL or pass "
                    "--store",
                    err=True,
                )
                raise typer.Exit(2)
            carry_from = (
                CarryFrom(from_run, client=client)
                if client is not None
                else CarryFrom(from_run, _open(absolute(store) if store else None))
            )
        notes_from = (
            NotesFrom(client=client)
            if client is not None
            else NotesFrom(
                root=absolute(store) if store else default_root(),
                blocked=blocked
                or (
                    "the notes are in the cloud store, which prepare reads through the API"
                    if selects_cloud(store)
                    else None
                ),
            )
        )
        with refused():
            result = prepare_bundle(
                path,
                repo,
                tuple(include or ()),
                tuple(exclude or ()),
                owners,
                carry_from,
                notes_from,
                without_notes,
            )
    except (GitError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    for warning in result.warnings:
        typer.echo(f"warning: {warning}", err=True)
    for problem in result.problems:
        typer.echo(f"problem: {problem}", err=True)
    if result.reported:
        typer.echo(f"report: {path / 'preflight.md'}")
    if not result.ready or result.index is None:
        raise typer.Exit(1)
    typer.echo(f"ready  content sha256 {result.index.content_sha256}")


@app.command()
def scope(
    path: Annotated[Path, typer.Argument(help="Handoff directory that prepare made ready.")],
    proof: Annotated[
        Path, typer.Option(help=f"Output of {relay_command('prove')} --json for this handoff.")
    ],
    chosen_by: Annotated[
        list[str] | None,
        typer.Option(
            help="Who chose the tiers: owner, default (small first) or advice. A bare value covers "
            "every task; TASK=VALUE sets one. Repeatable (default: default)."
        ),
    ] = None,
    allow_unproven: Annotated[
        bool, typer.Option(help="Record a handoff the proof did not prove, and say which tasks.")
    ] = False,
) -> None:
    """Record how the handoff was scoped, as attachments/scoping.json. Nothing is sent anywhere.

    The proof must describe the handoff as it is now. Run relay prepare DIR --repo REPO
    again afterwards, so the bundle lists the record.
    """
    path, proof = absolute(path), absolute(proof)
    if not (path / "run.yaml").is_file():
        typer.echo(f"{path} has no run.yaml", err=True)
        raise typer.Exit(2)
    try:
        result = scope_handoff(path, proof, list(chosen_by or ()), allow_unproven)
    except OSError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    for problem in result.problems:
        typer.echo(f"problem: {problem}", err=True)
    if result.notice:
        typer.echo(f"warning: {result.notice}", err=True)
    if result.problems or result.path is None:
        raise typer.Exit(1)
    again = prepare_command(path, None)
    typer.echo(f"wrote {result.path}; run {again} again so the bundle lists it")


@app.command()
def estimate(
    context: typer.Context,
    path: Annotated[Path, typer.Argument(help="Handoff directory that prepare made ready.")],
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
    advice: Annotated[
        bool,
        typer.Option(
            "--advice",
            help="Also ask the API's routing service for each task's chance of passing.",
        ),
    ] = False,
) -> None:
    """Record what past runs say each task is likely to cost, as attachments/estimate.json.

    Reads accepted and failed tasks from the store a submit from this shell would go to, groups their
    settled spend by tier and task kind (the newest 25 runs), and keeps the middle half of it (first to third
    quartile) beside each task's budget. A tier and kind with fewer than five past tasks has no
    history, and review says so. Nothing is sent and no model is called, unless --advice sends
    the manifest and brief to the API, which asks its routing service for the chance each task
    has of an accepted result and keeps the answer for repeat asks. That needs the API, not
    --store, a deployment that turns it on, and a repository on its routing list. Run relay
    prepare DIR --repo REPO again afterwards, so the bundle lists the file.
    """
    path = absolute(path)
    if not (path / "run.yaml").is_file():
        typer.echo(f"{path} has no run.yaml", err=True)
        raise typer.Exit(2)
    client = client_for(context, store, api_url, auth_dir)
    if advice and client is None:
        typer.echo(
            "--advice asks the API: set RELAY_API_URL and log in, and leave out --store", err=True
        )
        raise typer.Exit(2)
    ask = None if not advice or client is None else asker(client)
    try:
        history = _spent(client, store, _repository(path))
        host = None if client is None else client.host
        result = estimate_handoff(path, history, datetime.now(UTC).date(), ask, host)
    except (StoreError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    for problem in result.problems:
        typer.echo(f"problem: {problem}", err=True)
    if result.notice:
        typer.echo(f"warning: {result.notice}", err=True)
    if result.problems or result.path is None:
        raise typer.Exit(1)
    typer.echo(f"wrote {result.path}; {next_step(path)}")


def _repository(path: Path) -> str | None:
    """The repository run.yaml names, or None when it cannot be read, which `estimate` reports."""
    manifest = read_handoff(path)[0]
    return None if manifest is None else manifest.source.repository


def _spent(client: ApiClient | None, store: Path | None, repository: str | None) -> SpentHistory:
    if client is not None:
        with refused():
            return spend_history(client, ASK_RUNS, repository)
    backend = _open(store)
    return spent_history(backend.records, backend.inputs, backend.evidence, ASK_RUNS)


@app.command()
def review(
    context: typer.Context,
    path: Annotated[Path, typer.Argument(help="Prepared handoff directory.")],
    repo: Annotated[
        Path | None,
        typer.Option(
            help="Checkout to compare with: it must be the top of a checkout of the repository "
            "run.yaml names, at the pinned commit."
        ),
    ] = None,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the same content as JSON.")
    ] = False,
    from_run: FromRunOption = None,
) -> None:
    """Show everything a submit agrees to, on one screen. Queues nothing.

    A handoff prepared with --from-run has CARRIED, CHANGED and OPEN blocks: the tasks taken over
    from that run, the ones it had accepted that run again and why, and the rest with why. The
    ceiling counts the tasks that run only, and what the earlier run spent on the carried ones is
    shown beside it. With --from-run RUN here, the screen is refused when the bundle carries from
    another run.

    Every listed file is read once and checked against bundle.json, then the store's own
    pre-queue checks run over the same bytes, so a directory submit would refuse is not shown.
    The screen says where a submit from this shell would go and whether it could sign in, by the
    settings submit reads, and prints the submit command with the flags that chose the
    destination. It reads the stored login only to see that a usable one exists, prints nothing
    from it. The one request it makes, when the submit goes to the cloud API and could sign in
    there, asks whether relay may publish to the repository; an expired access token is
    refreshed for it.

    Exit 0: prepared, current, and a submit needs no flag beyond the ones for the store. Exit 1:
    prepared and current, with something the owner has to settle before a submit: the gross
    ceiling is over the approval line (status needs_approval, submit needs --approve-ceiling),
    a submit to the cloud API could not sign in from this shell, for want of a setting or a
    login (status cannot_authenticate; a local store needs no sign-in),
    relay may not publish to the repository yet (status cannot_publish_yet, submit needs
    --publish-later),
    with --repo, the target branch is not on origin (status no_target_branch; the screen's
    PROBLEMS section names it),
    the scoping record's proof did not prove the handoff (status unproven, submit needs
    --allow-unproven), or an open decision in decisions.jsonl (status blocked; prepare never
    leaves an index beside one, so this follows only a hand edit). When more than one applies
    the screen states each, the status is the first of blocked, needs_approval, unproven,
    cannot_publish_yet, no_target_branch, cannot_authenticate, and
    "settle" in --json lists them all. Exit 2: not prepared, changed since prepare, built from
    another repository than --repo, refused by the store's checks, or unreadable; no screen is
    printed, only why, and any open decisions.
    """
    path = absolute(path)
    repo = absolute(repo) if repo is not None else None
    store = absolute(store) if store is not None else None
    auth_dir = absolute(auth_dir) if auth_dir is not None else None
    found = destination(context, store, api_url, auth_dir)
    may_publish = None
    if found["kind"] == "api":
        ready = found["sign_in"]["ready"]
        client = client_for(context, store, api_url, auth_dir) if ready else None
        named = _repository(path)
        answer = UNKNOWN if named is None else publishable(client, named)
        may_publish = lambda _: answer  # noqa: E731
        # Asking can refresh the login or drop a refused one, so the screen reads it again.
        found = destination(context, store, api_url, auth_dir)
    data = build_review(path, repo, found, from_run, may_publish)
    typer.echo(json.dumps(data, indent=2) if as_json else render_review(data), nl=as_json)
    raise typer.Exit(data["exit_code"])


@app.command()
def submit(
    context: typer.Context,
    path: Annotated[Path, typer.Argument(help="Prepared handoff directory.")],
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
    idempotency_key: Annotated[
        str | None,
        typer.Option(
            help="Names this submission. The same key always returns the same run; "
            "by default the key is the bundle's content hash, so pass a new one "
            "to queue an unchanged bundle again."
        ),
    ] = None,
    approve_ceiling: Annotated[
        str | None,
        typer.Option(
            help=f"The gross ceiling, as {relay_command('review')} prints it, e.g. 27.20. Required when it is "
            "over the $25 approval line, and checked against it whenever given."
        ),
    ] = None,
    allow_unproven: Annotated[
        bool,
        typer.Option(help="Submit a handoff whose scoping record says the proof did not prove it."),
    ] = False,
    from_run: FromRunOption = None,
    publish_later: Annotated[
        bool,
        typer.Option(
            help="Submit to the cloud even though relay may not publish to the repository yet."
        ),
    ] = False,
) -> None:
    """Store a prepared bundle unchanged and queue it as a run.

    With --from-run RUN, refused unless the bundle carries from that run. The queue checks the
    carried tasks against the store's records and refuses a bundle whose record does not match.

    Refused, before anything is stored or sent, when the gross ceiling is over the approval line
    and --approve-ceiling does not equal it, or when the scoping record is not proven and
    --allow-unproven is not given. A handoff with no scoping record is not held to the second.
    A run for the cloud is also refused when the repository is not in relay's list of those it
    may publish to and --publish-later is not given; when the API cannot say, it is queued.
    A directory that no longer matches bundle.json is refused; the one exception is the file
    store, where a replay of a bundle already queued is answered without reading the directory.
    """
    path = absolute(path)
    store = absolute(store) if store is not None else None
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
    again = prepare_command(path, None)
    try:
        client = client_for(context, store, api_url, auth_dir)
        if client is not None:
            with refused(f"nothing was queued; run {again} again"):
                found, created = remote_submit(
                    client,
                    path,
                    idempotency_key,
                    approve_ceiling=approve_ceiling,
                    allow_unproven=allow_unproven,
                    from_run=from_run,
                    publish_later=publish_later,
                    warn=lambda line: typer.echo(line, err=True),
                )
            run_id, state = found["run_id"], found["state"]
        else:
            backend = _open(store)
            result = submit_bundle(
                path,
                backend.records,
                backend.inputs,
                actor,
                datetime.now(UTC),
                idempotency_key,
                approve_ceiling,
                allow_unproven,
                from_run,
            )
            run_id, state, created = result.run.run_id, result.run.state.value, result.created
    except SubmitError as error:
        for problem in error.problems:
            typer.echo(f"problem: {problem}", err=True)
        if isinstance(error, GateError):
            typer.echo("nothing was queued", err=True)
        else:
            typer.echo(f"nothing was queued; run {again} again", err=True)
        raise typer.Exit(1) from None
    except IdempotencyConflictError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except (StoreError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    note = "" if created else "  (already submitted)"
    typer.echo(f"run {run_id}  {state}{note}")


@app.command()
def status(
    context: typer.Context,
    run: RunArgument,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Show where a run stands."""
    client = client_for(context, store, api_url, auth_dir)
    data = _report(client, run, store, detail=True)
    backend = None if client is not None else _open(store)
    short = reports.status(data, local=client is None, store=None if store is None else str(store))
    typer.echo(short + status_notes(client, backend, data), nl=False)


@app.command()
def report(
    context: typer.Context,
    run: RunArgument,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON, not Markdown.")] = False,
) -> None:
    """Print a run's report: its inputs, tasks, and history."""
    data = _report(client_for(context, store, api_url, auth_dir), run, store)
    if as_json:
        typer.echo(json.dumps(data, indent=2, sort_keys=True))
    else:
        typer.echo(reports.render(data), nl=False)


@app.command()
def publish(
    context: typer.Context,
    run: Annotated[
        str | None, typer.Argument(help="Run id, or the start of one. Not with --requested.")
    ] = None,
    store: StoreOption = None,
    remote: Annotated[
        str | None,
        typer.Option(
            help="Where to push the run's branch. Defaults to git@github.com:<repository>.git."
        ),
    ] = None,
    identity: Annotated[
        Identity | None,
        typer.Option(
            "--as",
            help="app publishes as the GitHub App from RELAY_GITHUB_APP_ID and "
            "RELAY_GITHUB_APP_KEY_FILE; owner uses your SSH key and GitHub CLI login. "
            "Defaults to app, or to owner on this machine when no App is configured.",
            show_default=False,
        ),
    ] = None,
    requested: Annotated[
        bool,
        typer.Option(
            "--requested",
            help="Instead of one run, publish as the app every run whose owner asked for it "
            "from the dashboard. Works on the file store or the cloud store.",
        ),
    ] = False,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Publish a finished run. Nothing is merged.

    With an API URL set and none of --store, --remote, --as owner or --requested, it asks the API.

    The request is recorded, and the worker machine pushes the branch and opens the pull request.

    --store, --remote, --as owner and --requested force a push from this machine instead.

    Without an API URL it pushes the branch and opens the pull request from this machine too.

    --requested publishes as the app every run whose owner asked for it from the dashboard.
    """
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
    if (run is not None) == requested:
        typer.echo("give a run, or --requested and no run", err=True)
        raise typer.Exit(2)
    if requested and (identity is Identity.OWNER or remote is not None):
        typer.echo("--requested publishes as the app, to the repository's own remote", err=True)
        raise typer.Exit(2)
    asks_api = not requested and remote is None and identity is not Identity.OWNER
    client = client_for(context, store, api_url, auth_dir) if asks_api else None
    if client is not None:
        assert run is not None
        try:
            with refused():
                typer.echo(request_publish(client, run))
        except (StoreError, OSError) as error:
            typer.echo(str(error), err=True)
            raise typer.Exit(2) from None
        return
    require_direct_store(context, store, "publish")
    try:
        refuse_option_like(remote)
        if requested:
            failed = publish_requested(
                open_backend(store),
                actor,
                say=typer.echo,
                warn=lambda line: typer.echo(line, err=True),
            )
        else:
            assert run is not None
            typer.echo(_publish_one(_open(store), run, actor, remote, identity))
            failed = False
    except AppConfigError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    except (PublishError, StaleVersionError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except (StoreError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    except Exception as error:
        typer.echo(f"publish failed unexpectedly ({type(error).__name__})", err=True)
        raise typer.Exit(1) from None
    if failed:
        raise typer.Exit(1)


def _publish_one(
    backend: Backend, run: str, actor: Actor, remote: str | None, identity: Identity | None
) -> str:
    run = resolve(backend.records, run)
    record = backend.records.run(run)
    now = datetime.now(UTC)
    if identity is None:
        identity = Identity.APP if app_configured() else Identity.OWNER
        if identity is Identity.OWNER and record.state is not RunState.COMPLETED_WITH_PR:
            typer.echo("no GitHub App is configured, so publishing as owner")
    if identity is Identity.APP and record.state is not RunState.COMPLETED_WITH_PR:
        result = publish_as_app(backend, record, actor, now, remote)
    else:
        result = publish_run(
            backend.records,
            backend.inputs,
            backend.scratch,
            run,
            GitHubCli(),
            actor,
            now,
            remote,
            evidence=backend.evidence,
            control=backend.control,
        )
    line = f"{result.branch}  {result.url}"
    if record.state is not RunState.COMPLETED_WITH_PR:
        line = f"published as {identity.value}\n{line}"
    return line


def _open(store: Path | None) -> Backend:
    return file_backend(store or default_root())


def _report(
    client: ApiClient | None, run: str, store: Path | None, detail: bool = False
) -> dict[str, Any]:
    """The run's report. With `detail`, the API's run detail, which has what `status` reads."""
    try:
        if client is not None:
            with refused():
                if not detail:
                    return remote_report(client, run)
                found = remote_detail(client, run)
            if found["run"]["state"] == "damaged":
                typer.echo(_damaged_line(found), err=True)
                raise typer.Exit(2)
            return found
        backend = _open(store)
        return reports.build(
            backend.records, backend.inputs, backend.evidence, resolve(backend.records, run)
        )
    except (ValueError, DamagedRecordError) as error:
        cause = error.__cause__ if isinstance(error.__cause__, Exception) else error
        unread = f"{sentences.DAMAGED_PARTS['records']}: {explain(cause)}"
        typer.echo(sentences.damaged(run, unread), err=True)
        raise typer.Exit(2) from None
    except (StoreError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None


def _damaged_line(found: dict[str, Any]) -> str:
    """What `status` says of a run the API answers for as damaged."""
    part, state = found["unreadable"]["part"], found["unreadable"]["state"]
    unread = sentences.DAMAGED_PARTS.get(part, sentences.DAMAGED_PART)
    stored = "" if state is None else f"; its stored state is {state}"
    return sentences.damaged(found["run"]["run_id"], f"{unread}{stored}")


@app.command()
def runs(
    context: typer.Context,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
    limit: Annotated[
        int, typer.Option(min=1, max=LIST_LIMIT_MAX, help="Runs to show per page.")
    ] = 50,
    before: Annotated[
        str | None, typer.Option(help="Cursor a previous page printed, to show the next one.")
    ] = None,
    state: Annotated[
        list[RunState] | None, typer.Option(help="Only runs in this state. Repeatable.")
    ] = None,
    every_page: Annotated[
        bool, typer.Option("--all", help="Follow the cursor to the last page.")
    ] = False,
) -> None:
    """List runs, newest first."""
    states = tuple(item.value for item in state or ())
    try:
        client = client_for(context, store, api_url, auth_dir)
        backend = None if client is not None else _open(store)
        banner = store_pause(client, backend)
        if banner is not None:
            typer.echo(f"store {banner}")
        cursor = before
        while True:
            if client is not None:
                with refused():
                    page, cursor, unread = remote_runs(client, limit, cursor, states)
            else:
                assert backend is not None
                local = backend.records.runs(limit, cursor)
                shown = [item for item in local.runs if not states or item.state.value in states]
                held = backend.records.summaries([item.run_id for item in shown])
                page = [
                    {
                        "run": item.model_dump(mode="json"),
                        "summary": held[item.run_id].model_dump(mode="json")
                        if item.run_id in held
                        else None,
                    }
                    for item in shown
                ]
                cursor = local.next
                unread = list(local.damaged)
            for item in page:
                typer.echo(run_line(item))
            if unread:
                typer.echo(f"records that cannot be read: {', '.join(unread)}")
            if cursor is None or not every_page:
                break
    except (StoreError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    if cursor is not None:
        typer.echo(f"more: {relay_command('runs')} --before {cursor}")
