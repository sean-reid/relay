---
name: handoff
description: Hand a design decided in this conversation to relay, which works it unattended in sandboxes. Writes the handoff, proves each check fails now, shows the owner the confirmation screen, and submits only after an explicit yes.
---

Hand a decided design to relay. The commands do the mechanical parts. You do the judgment: the task split, the brief, the checks, the tier, and the owner's yes. The owner is the person you are talking to. `agentctl` and `relay-controller` come with relay. When they are not on the PATH, find the relay checkout through this skill's own folder, which links into it from the project's `.claude/skills` or from `~/.claude/skills`, and put `uv run --project "$RELAY"` before every command below, the printed submit command included:

```
RELAY=
for d in "$(git rev-parse --show-toplevel 2>/dev/null || pwd)/.claude/skills/handoff" ~/.claude/skills/handoff; do
  r=$(cd "$(readlink -f "$d")/../.." 2>/dev/null && pwd)
  if [ -f "$r/skills/handoff/SKILL.md" ] && [ -d "$r/packages/controller" ]; then RELAY=$r; break; fi
done
```

If RELAY is empty, stop and ask the owner where relay is.

Always pass `--repo`: it must be the top of a checkout whose origin is the repository the handoff names, and prepare refuses any other before it writes anything.

Refuse, and say why in one sentence, when:
- nothing is decided yet, or the owner has questions left to answer. An open line in `decisions.jsonl` blocks prepare.
- a piece of the work has no check that can fail today. Say what you would need to be able to check it.
- the repo has uncommitted work the owner has not agreed to commit or leave out (step 1).

Steps:

1. Read the repo. `git -C $REPO status --short` must print nothing, and `git -C $REPO remote get-url origin` must print an OWNER/NAME style URL. Without an origin, init stops with `the checkout has no origin remote to take the repository from`. Commit anything workers need first: stubs, tests, config. The handoff pins HEAD, and uncommitted files are not in it.
2. Make a work directory outside the repo: `WORK=$(mktemp -d)`. Never put the spec, brief, held-out files or handoff inside the repo.
3. Split the design into tasks. One task per piece that can be checked on its own. Each has an `id`, `goal`, `writable_paths` as narrow as the files it must touch, `checks`, `depends_on` for order, and `context` files. Tasks that do not depend on each other must not share writable paths; init refuses with `tasks parser and cli do not depend on each other but may both write src/kvlib/parser.py and src/kvlib/**`.
4. Write `$WORK/brief.md`. A worker sees only the brief, the context files and the tree, never this conversation. State: the files and exact names and signatures to build, every rule and error case in plain words, which task goes first, the commands that must pass when done, that further hidden checks exist and it should build to the rules, and what is out of scope. Do not paste the held-out tests. Do not write "as we discussed". Context paths must exist at HEAD, and a secret-looking name is refused.
5. Write the checks (see Checks). Commit a stub that fails by assertion or `NotImplementedError`, not by a missing import, or the check fails for the wrong reason.
6. Scan `brief.md`, the context files and the held-out files for credentials: `grep -nEi 'token|secret|password|api[_-]?key|BEGIN [A-Z ]*PRIVATE' $WORK/brief.md`, and the same over each context file. Never open `.dev.vars`, `~/.relay/env`, key files or token stores. The tool refuses secret file names but cannot read what is inside a file.
7. Write `$WORK/spec.yaml` and run init:

   ```
   agentctl init $WORK/spec.yaml --out $WORK/handoff --repo $REPO
   ```

   It prints `wrote ...; next: agentctl prepare ... --repo ...`. Warnings are real: read them.
8. Prepare:

   ```
   agentctl prepare $WORK/handoff --repo $REPO
   ```

   Success ends with `ready  content sha256 ...`. A refusal says what is wrong, for example an open decision, a context path missing at HEAD, uncommitted changes, or `--repo ... is a checkout of X, but run.yaml names Y`.
9. Prove, and keep the JSON:

   ```
   relay-controller prove $WORK/handoff
   relay-controller prove $WORK/handoff --json > $WORK/proof.json
   ```

   Each command check runs in the image of its environment, as a worker runs it, so Docker must be running (a Lean-only handoff needs none); the first run builds the images. Without Docker, prove exits 4 and says so. Only then pass `--runner local` to both commands, which runs the checks on this machine with its own tools, and the table says so.

   Read the table. Exit 0 and a closing line of `every check fails as a check` is the goal; a handoff with Lean checks closes with how many were not executed (see Lean proof handoffs). Fix every `unproven` and `wrong_reason` line. Weak is allowed; tell the owner which task is weak and why.
10. Scope. The tier is small unless the owner chose another. Leave `--chosen-by` off when you used small by default. When the owner named the tier of one task, pass `--chosen-by TASK=owner` for that task; a bare `--chosen-by owner` claims every task.

    ```
    agentctl scope $WORK/handoff --proof $WORK/proof.json
    ```

    A proof that does not prove is refused: `the proof does not prove the handoff (tasks parser, cli); fix them, or pass --allow-unproven to record it anyway`. Do not pass `--allow-unproven` on your own. Only the owner can ask for an unproven handoff to be sent. The review screen then names the unproven tasks, and submit needs the same flag.
11. Prepare again (the new attachment changes the bundle), with `--repo`:

    ```
    agentctl prepare $WORK/handoff --repo $REPO
    ```

12. Review, and show it:

    ```
    agentctl review $WORK/handoff --repo $REPO
    ```

    Paste the whole output into your reply, unedited, and never summarise it in its place. The screen shows each check's command and whether it is held out, the writable and protected paths, the money, where the submit will go (`a submit from this shell goes to the cloud API at HOST`, or `... to the local store at PATH`), whether this shell can sign in there, and at the bottom the exact submit command. For the cloud the line ends one of three ways: `and this shell is signed in`; `and this shell has a login whose access token has expired; submit will refresh it, which review cannot check`; or `but it would stop: REASON`, followed by each unset or unusable setting and, when a login is what is missing, the command that signs in. When the settings came from the environment the screen adds `the submit command needs the same environment:` and the variable names. The screen goes to stdout. Below it add only the text of `brief.md`, which the screen names by size and hash, and one line on any weak task. Then ask one question: submit exactly this? Exit 0 means nothing is left to settle. Exit 1 means the owner has something to settle first and the screen says what: a ceiling over the $25 line (the command then carries `--approve-ceiling AMOUNT`), an unproven proof (`--allow-unproven`), or a submit that could not sign in (status `cannot_authenticate`: the owner signs in with the command the screen prints or sets what it names, and you run this step again). Exit 2 means no screen: it names the reason (`not current: brief.md changed since prepare`, or the repository is not the handoff's). Fix it and run step 11 and this step again.
13. Submit only after an explicit yes to that screen. If anything changed since it was shown (a file, the brief, a commit in the repo, the tier), go back to step 11 and show the new screen. For a changed spec (a goal, a task, a tier, a check), run init again into a new `--out` directory and go on from step 8; the old proof does not carry over, so prove and scope again.

    Run the submit command exactly as the last line of the screen printed it. Add no flag it did not print, and no `--store` or `RELAY_*` setting. Run it in the shell that rendered the screen: when the screen named environment variables, the command works only where they are set, and `--env-file` and `--auth-dir` are in the command only if they were typed. When it carries `--approve-ceiling`, the owner's yes must name that amount. The output is `run RUN_ID  queued`. A refusal says why and queues nothing.
14. Tell the owner: the run id; `agentctl report RUN_ID` and `agentctl runs` show it; `agentctl questions` lists what the workers could not settle. In the cloud the worker machine starts by itself. For the local store, give the owner the command that works the run, `relay-worker run RUN_ID --month-limit-usd AMOUNT`, and let them choose the amount. Then stop. Do not start a worker, run the controller, or poll. Submitting the same bundle twice returns the same run (`already submitted`); a second run needs `--idempotency-key NEW` and the owner's word.

Spec shape:

```
brief: brief.md
project_id: kvlib
tasks:
  - id: parser
    kind: code
    goal: One sentence a worker can act on.
    tier: small
    writable_paths: ["src/kvlib/parser.py"]
    checks: [parser-basic, parser-edge, existing-tests]
    context: [src/kvlib/text.py]
  - id: cli
    kind: code
    goal: ...
    writable_paths: ["src/kvlib/cli.py"]
    checks: [cli-basic]
    depends_on: [parser]
checks:
  - id: parser-basic
    argv: [pytest, -q, tests/test_parser.py]
    timeout_seconds: 120
    protected_paths: ["tests/**", "pyproject.toml"]
  - id: parser-edge
    argv: [pytest, -q, checks/test_parser_edge.py]
    timeout_seconds: 120
    held_out: held-parser
    feedback_pattern: "FAILED checks/test_parser_edge.py::test_[a-z_]+"
  - id: existing-tests
    argv: [pytest, -q, tests/test_text.py]
    timeout_seconds: 120
    protected_paths: ["tests/**", "pyproject.toml"]
    regression_guard: true
  - id: cli-basic
    argv: [pytest, -q, tests/test_cli.py]
    timeout_seconds: 120
    protected_paths: ["tests/**", "pyproject.toml"]
```

A spec naming a tier other than `small`, `standard` or `top`, an `environment`, or a task kind other than `code`, `lean_proof` or `documentation` is refused with the field named. The spec has no `environment` key. A Go, Rust or TypeScript task sets `language: go`, `rust` or `typescript`, and `agentctl init --help` says what each one protects and needs committed. Sandboxes have no network.

Checks:
- Strong: it fails now, uses held-out files, and nothing it runs is the worker's to change.
- Adequate: it fails now, and protected paths cover every file it runs or reads.
- Weak: it fails now, but it runs a file the worker may write, or its command cannot be read (shell syntax, `make`, `npm`, `python -c`), or no file it runs is protected, or its exit status is not 1.
- Guard: a check that passes now, marked `regression_guard: true`, beside a check of the same task that fails now.
- Unproven: it passes now without the guard mark (`passes now, so it proves nothing`; mark it a guard or fix it so it fails), or it failed for the wrong reason: a collection or import error, `the output shows no test ran`, a missing test file, an exit status that is not a test failure. A task takes its weakest proving check's strength.
- Held-out: put the files in a directory beside the spec (`held_out: held-parser`). A file lands in the worker's tree at its path under that directory, and the check's `argv` uses that path. The path must not exist in the commit and no task may write it. With `held_out: held-parser` and an `argv` of `checks/test_parser_edge.py`, the file is `held-parser/checks/test_parser_edge.py`. For a held-out check prove prints the exit status and the number of pattern matches and no test output, so debug it by running its file yourself against a copy of the tree. Exit 2 is a collection error and exit 1 a failing test.
- Feedback pattern: the worker is told only that a held-out check failed plus the text the pattern matches. Match test names, never expected values. A pattern that never matches is a wrong reason.
- Protected paths: when a check lists none, init fills in `tests/**` and the Python config files and warns. A task that may write a protected path warns that its candidate will be refused. Give workers somewhere else to write tests, or none.
- A held-out test written in this conversation shares the design's blind spots. Start a fresh agent with only `brief.md`, ask for tests of the rules the brief states, review what it returns, and hold those out.

Money:
- Small tier first. Take every figure from the MONEY block of the review screen (`gross ceiling`, the model budget, the reserve). Do not add numbers yourself. The ceiling is the most the run is set up to spend.
- `tier` (`small`, `standard` or `top`) and `budget_usd` are per-task fields of the spec. Do not set `budget_usd` unless the owner names an amount. Money is a quoted decimal string, `budget_usd: "30.00"`; a bare number is refused. It is that task's model budget. The run adds a 20 percent reserve and the other tasks' budgets, so a $30.00 task gave a $39.20 ceiling: the amount the owner approves is the ceiling on the screen.
- With `--runner local`, a check's `argv` runs with the PATH of the `relay-controller` process. Under `uv run` in a relay checkout that includes relay's own `pytest`, whatever your shell has. In a container it sees only the image's tools.
- Over $25 the review screen says `over the $25 approval line` and exits 1, and submit refuses without `--approve-ceiling AMOUNT` equal to the ceiling. Get a yes that names the amount before you run it.

Uncommitted changes (prepare):
- A changed tracked file stops prepare: `pass --include PATH to capture them or --exclude PATH to leave them out`. Untracked files are left out silently; only `preflight.md` says `Left out`.
- `--include .env` is refused: `looks like a credential file and is never captured; exclude it`.
- `--include` of real work also needs `--owner-email ADDRESS`, then it changes the pinned commit, so the proof and scoping go stale. Prefer to ask the owner to commit, then start at step 7.

Lean proof handoffs (run no `lake` or `lean`):
- Task shape: `kind: lean_proof`, `proof_file`, `theorem`. No `goal`, `writable_paths` or `checks` are needed. The worker may write only the proof file.
- The proof file must be committed and clean, and the named theorem must still hold `sorry`. Its text at HEAD becomes the trusted statement, kept at `heldout/TASK/trusted/NAME.lean`.
- Init derives four checks per task: `TASK-builds`, `TASK-statement`, `TASK-axioms`, `TASK-kernel`. Only `propext`, `Classical.choice` and `Quot.sound` are allowed as axioms.
- `prove` runs no Lean. It confirms the proof file and the trusted statement both hold a `sorry`, and reports each check as `not_executed`, `unproven`, with `structure: ok`. Its closing line reads `4 Lean checks were not executed and their structure is in order; the run is their real test` (after `every other check fails as a check;` when the handoff has other checks). `scope` accepts that proof without `--allow-unproven`, and `review` shows the task as unproven and still exits 0. Say so to the owner; the real test is the run.
