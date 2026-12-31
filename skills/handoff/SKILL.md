---
name: handoff
description: Hand a design decided in this conversation to relay, which works it unattended in sandboxes. Writes the handoff, proves each check fails now, shows the owner the confirmation screen, and submits only after an explicit yes.
---

Hand a decided design to relay. The commands do the mechanical parts. You do the judgment: the task split, the brief, the checks, the tier, and the owner's yes. The owner is the person you are talking to. `agentctl` and `relay-controller` come with relay. When `command -v relay` finds it, they are on the PATH, so run every command below as written and skip the rest of this paragraph and the block. Otherwise the relay checkout is found through this skill's own folder, which links into it from the project's `.claude/skills` or from `~/.claude/skills`:

```
RELAY=
for d in "$(git rev-parse --show-toplevel 2>/dev/null || pwd)/.claude/skills/handoff" ~/.claude/skills/handoff; do
  r=$(cd "$(readlink -f "$d")/../.." 2>/dev/null && pwd)
  if [ -f "$r/skills/handoff/SKILL.md" ] && [ -d "$r/packages/controller" ]; then RELAY=$r; break; fi
done
in_relay() { uv run --project "$RELAY" "$@"; }
```

When they are not on the PATH, put `in_relay` before `agentctl` and `relay-controller` in every command below, the printed submit command included. When each command runs in a fresh shell, put the block, or `uv run --project "$RELAY"`, in the same call as the command.

If RELAY is empty and you know the folder this skill was loaded from, set RELAY to the folder two levels above it, links resolved. If RELAY is empty, stop and ask the owner where relay is.

Eight files sit beside this one. Open each only when its condition holds. A handoff that mixes kinds opens every file whose condition holds.

| File | Open it when |
| --- | --- |
| `checks.md` | a task is code or documentation: before you write a check, and when prove reports one of its checks as weak, unproven or the wrong reason |
| `bugfix.md` | the work fixes a reported bug, an issue or a stack trace, before you write its check |
| `refactor.md` | the work changes structure and not behavior, before you write its check |
| `change.md` | the work changes what existing code outputs or does on purpose, so the old tests would be wrong, before you write its check |
| `lean.md` | a task is a Lean proof (`kind: lean_proof`) |
| `large.md` | the work is several parts that build on each other, before you split it into tasks |
| `source.md` | the owner gave an issue, a `#N` or a LaTeX section to start from, before step 1 |
| `problems.md` | a command refuses or exits other than 0, the review screen says a submit could not sign in, or `git status` shows uncommitted work |

Always pass `--repo`: it must be the top of a checkout whose origin is the repository the handoff names, and prepare refuses any other before it writes anything.

Refuse, and say why in one sentence, when:
- nothing is decided yet, or the owner has questions left to answer. An open line in `decisions.jsonl` blocks prepare.
- a piece of the work has no check that can fail today. Say what you would need to be able to check it.
- the repo has uncommitted work the owner has not agreed to commit or leave out (step 1).

Steps:

1. When the owner gave an issue, a `#N` or a LaTeX section to start from, read source.md first. Read the repo. `git -C $REPO status --short` must print nothing, and `git -C $REPO remote get-url origin` must print an OWNER/NAME style URL. If either prints something else, read problems.md. Without an origin, init stops with `the checkout has no origin remote to take the repository from`. Commit anything workers need first: stubs, tests, config. The handoff pins HEAD, and uncommitted files are not in it.
   Then run `agentctl notes OWNER/NAME` for the repository. Treat its active notes as settled: do not ask the owner about anything one answers, and keep the path of a `narrow` note out of every task's `writable_paths`. Prepare records them, and review shows them under NOTES. Mention any proposed note, with its text and id, so the owner can run `agentctl notes OWNER/NAME accept ID` or `drop ID`. A proposed note reaches no brief until it is accepted.
2. Make a work directory outside the repo: `WORK=$(mktemp -d)`. Never put the spec, brief, held-out files or handoff inside the repo.
3. Split the design into tasks. One task per piece that can be checked on its own. When the pieces build on each other, read large.md first. Read lean.md before you write a task of kind `lean_proof`, which has a different shape. Each other task has an `id`, `goal`, `writable_paths` as narrow as the files it must touch, `checks`, `depends_on` for order, and `context` files. Tasks that do not depend on each other must not share writable paths; init refuses with `tasks parser and cli do not depend on each other but may both write src/kvlib/parser.py and src/kvlib/**`.
4. Write `$WORK/brief.md`. A worker sees only the brief, the context files and the tree, never this conversation. State: the files and exact names and signatures to build, every rule and error case in plain words, which task goes first, the commands that must pass when done, that further hidden checks exist and it should build to the rules, and what is out of scope. Do not paste the held-out tests. Do not write "as we discussed". Context paths must exist at HEAD, and a secret-looking name is refused.
5. Write the checks. Read checks.md before you write a check. A `lean_proof` task needs none. For a reported bug, also read bugfix.md; for a refactor, read refactor.md; for a change on purpose, read change.md. Commit a stub that fails by assertion or `NotImplementedError`, not by a missing import, or the check fails for the wrong reason. A refactor needs no stub, since its checks pass now.
6. Scan `brief.md`, the context files and the held-out files for credentials: `grep -nEi 'token|secret|password|api[_-]?key|BEGIN [A-Z ]*PRIVATE' $WORK/brief.md`, and the same over each context file. A hit is read, not a stop: a word in prose is fine, a value is not. Never open `.dev.vars`, `~/.relay/env`, key files or token stores. The tool refuses secret file names but cannot read what is inside a file.
7. Write `$WORK/spec.yaml`. `pull_title` says what the whole run achieves, as a Conventional Commit subject of at most 72 characters. `pull_description` says it in one to three sentences for someone who has not seen the plan. Neither lists tasks. List `requirements` from the plan, an `id` and one sentence each, and put `covers` on every check naming the requirements it enforces (a document or `lean_proof` task takes `covers` itself). Run init:

   ```
   agentctl init $WORK/spec.yaml --out $WORK/handoff --repo $REPO
   ```

   It prints `wrote ...; next: agentctl prepare ... --repo ...`. Warnings are real: read them.
8. Prepare:

   ```
   agentctl prepare $WORK/handoff --repo $REPO
   ```

   Success ends with `ready  content sha256 ...`. A refusal says what is wrong, for example an open decision, a context path missing at HEAD, uncommitted changes, or `--repo ... is a checkout of X, but run.yaml names Y`. Read problems.md on any refusal.
9. Prove, and keep the JSON:

   ```
   relay-controller prove $WORK/handoff --fakes
   relay-controller prove $WORK/handoff --fakes --json > $WORK/proof.json
   relay-controller vet $WORK/handoff
   ```

   `--fakes` also reruns each failing check against trivial wrong implementations of the Python files its task may write (an empty module, constant returns, identity, `NotImplementedError`) and prints `rejects k/n` for it. A check that passes with one is weak, and a task is unproven when one fake passes every check of it that fails now: tighten the assertions until no fake does. Tasks in other languages print `fakes skipped`.

   Each command check runs in the image of its environment, as a worker runs it, so Docker must be running (a Lean-only handoff runs its checks in the Lean image when Docker answers, and otherwise reads structure, which the table shows as `not_executed` with the reason beside it); the first run builds the images. Without Docker, prove exits 4 and says so when the handoff has command checks. Only then pass `--runner local` to both commands, which runs the checks on this machine with its own tools, and the table says so.

   Read the table. Exit 0 and a closing line of `every check fails as a check` is the goal; a handoff whose Lean checks could not run closes with how many were not executed (lean.md has the line). Fix every `unproven` and `wrong_reason` line; checks.md says what each strength means. Weak is allowed; tell the owner which task is weak and why.

   Say which lock each environment installs from (uv.lock or requirements.txt, package-lock.json, go.sum, Cargo.lock, .terraform.lock.hcl), and that a worker cannot change it: init protects those files by default, and its warnings name what the install refuses. If the work needs a different lock, commit the lock first and run init again from that commit, or mark the task `dependencies: change` and tell the owner its checks run against the old lock, so they re-submit from the new commit.

   `vet` never blocks a submit, and without `--try-proofs` it is free and offline; with it, it spends model money (lean.md says how much). A plain rerun keeps earlier proof attempts for statements that have not changed. When the owner has approved model spend, also run `relay-controller vet $WORK/handoff --wrong-implementations` with `--try-proofs` if the handoff has Lean statements: a cheap model writes three wrong implementations of each code task, up to $0.40 a task (`--wrong-spend-usd`), and every check runs on each in the task's image with no network. The review screen shows `rejects k/n` for each check beside the fakes line. A check that passes one that another check rejects reads WEAK, and a sole such check leaves the task UNPROVEN; tighten its assertions. One that every check passes is listed as "passed every check: read it" with its diff path, because it may be correct; read it, and add a check if it is wrong. Held-out check text never goes to the model. It writes the trace of requirements to checks that the review screen shows, and prints each requirement no check covers and each check that covers none. Fix those in the spec, run init again from step 8, and name any gap you leave in your reply. Run `vet` last, just before the final prepare; after a re-prove, run prepare first.
10. Scope. The tier is small unless the owner chose another. Leave `--chosen-by` off when you used small by default. When the owner named the tier of one task, pass `--chosen-by TASK=owner` for that task; a bare `--chosen-by owner` claims every task.

    ```
    agentctl scope $WORK/handoff --proof $WORK/proof.json
    ```

    A proof that does not prove is refused: `the proof does not prove the handoff (tasks parser, cli); fix them, or pass --allow-unproven to record it anyway`. Do not pass `--allow-unproven` on your own. Only the owner can ask for an unproven handoff to be sent. The review screen then names the unproven tasks, and submit needs the same flag.
11. Record what past runs cost, then prepare again (the new attachments change the bundle), with `--repo`. Without the estimate the review screen says none was made:

    ```
    agentctl estimate $WORK/handoff
    agentctl prepare $WORK/handoff --repo $REPO
    ```

12. Review, and show it:

    ```
    agentctl review $WORK/handoff --repo $REPO
    ```

    Paste the whole output into your reply, unedited, and never summarise it in its place. The screen shows each check's command and whether it is held out, the writable and protected paths, the money, where the submit will go (`a submit from this shell goes to the cloud API at HOST`, or `... to the local store at PATH`), whether this shell can sign in there, and at the bottom the exact submit command. When the settings came from the environment the screen adds `the submit command needs the same environment:` and the variable names. The screen goes to stdout. Below it add only the text of `brief.md`, which the screen names by size and hash, and one line on any weak task. Then ask one question: submit exactly this? Exit 0 means nothing is left to settle. Any other exit means read problems.md before you go on.
13. Submit only after an explicit yes to that screen. If anything changed since it was shown (a file, the brief, a commit in the repo, the tier), go back to step 11 and show the new screen. For a changed spec (a goal, a task, a tier, a check), run init again into a new `--out` directory and go on from step 8; the old proof does not carry over, so prove and scope again.

    Run the submit command exactly as the last line of the screen printed it. Add no flag it did not print, and no `--store` or `RELAY_*` setting. Run it in the shell that rendered the screen: when the screen named environment variables, the command works only where they are set, and `--env-file` and `--auth-dir` are in the command only if they were typed. When it carries `--approve-ceiling`, the owner's yes must name that amount. The output is `run RUN_ID  queued`. A refusal says why and queues nothing.
14. Tell the owner: the run id; `agentctl report RUN_ID` and `agentctl runs` show it; `agentctl questions` lists what the workers could not settle. In the cloud the worker machine starts by itself. For the local store, nothing works the run until they do, and unless `command -v relay` found it, their terminal has no `relay-worker` or `agentctl` on the PATH. Give them these three commands in one code block, with the run id filled in and the value of `$RELAY` written out in place of CHECKOUT, and let them choose the amount: `uv run --project "CHECKOUT" relay-worker run RUN_ID --month-limit-usd AMOUNT`, then `uv run --project "CHECKOUT" agentctl status RUN_ID`, then `uv run --project "CHECKOUT" agentctl publish RUN_ID --as owner`. When `command -v relay` found it, leave `uv run --project "CHECKOUT"` off each. When the submit command carried `--store`, append the same `--store` to all three. Then stop. Do not start a worker, run the controller, or poll. Submitting the same bundle twice returns the same run (`already submitted`); a second run needs `--idempotency-key NEW` and the owner's word.

Rerunning a handoff after a run ended with tasks left: add `--from-run RUN` to the prepare in step 11, with `--store STORE` when the run is in a local store, and nothing else changes. Tasks that run had accepted, with the same goal, writable paths, checks and dependencies, and a commit that still applies, are carried and not run again. The screen gets a CARRY block (CARRIED, CHANGED, OPEN) that gives each reopened task a reason; paste it with the rest and say which tasks run again. The ceiling leaves out the budgets of carried tasks but keeps the whole escalation pool, and what the earlier run spent is shown beside it. A run in the cloud is read through the API, and whether its commits still apply is checked when the new run starts. A task you renamed is paired with its old one by `carry: {new: old}` in the spec, and only that way: never write one the owner did not ask for. An old id that is not in the earlier run shows up at prepare, as an open task with the reason. The submit command on the screen ends in `--from-run RUN`; leave it.

Spec shape:

```
brief: brief.md
project_id: kvlib
pull_title: "feat: read key=value files and print them"
pull_description: "Adds a parser for key=value files and a command that prints what it read. Nothing existing changes."
escalate_to: standard
requirements:
  - id: parses-pairs
    text: A file of key=value lines parses to a mapping.
  - id: prints-pairs
    text: The command prints the pairs it read.
  - id: text-unchanged
    text: The existing text helpers behave as before.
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
    covers: [parses-pairs]
  - id: parser-edge
    argv: [pytest, -q, checks/test_parser_edge.py]
    timeout_seconds: 120
    held_out: held-parser
    feedback_pattern: "FAILED checks/test_parser_edge.py::test_[a-z_]+"
    covers: [parses-pairs]
  - id: existing-tests
    argv: [pytest, -q, tests/test_text.py]
    timeout_seconds: 120
    protected_paths: ["tests/**", "pyproject.toml"]
    regression_guard: true
    covers: [text-unchanged]
  - id: cli-basic
    argv: [pytest, -q, tests/test_cli.py]
    timeout_seconds: 120
    protected_paths: ["tests/**", "pyproject.toml"]
    covers: [prints-pairs]
```

A spec naming a tier other than `small`, `standard` or `top`, an `environment`, or a task kind other than `code`, `lean_proof` or `documentation` is refused with the field named. The spec has no `environment` key. A Go, Rust, TypeScript, shell, tofu or Lean task sets `language: go`, `rust`, `typescript`, `shell`, `tofu` or `lean`, and `agentctl init --help` says what each one protects and needs committed. `language: rust@1.100` names a version, and a version relay has no environment for is refused with the ones it has. Init also reads the repo's pin at the source commit and refuses one the sandbox does not run for Lean (`lean-toolchain`), Rust (`rust-toolchain[.toml]`) and Go (the `go` and `toolchain` lines of `go.mod`), naming the file, since the sandbox cannot fetch another toolchain. A Node `engines.node` or Python `requires-python` mismatch, or a pin it cannot parse, is a warning. Sandboxes have no network.

Money:
- Small tier first, with `escalate_to: standard` in the spec unless the owner asks for `top` or for none. A code or `lean_proof` task below that tier then moves up to it once when its attempts or budget there run out or it fails the same way twice, paid from a pool that by default adds $3.00 to the ceiling for each such task ($12.00 for `top`). Leave the line out when the owner said no, or when no code or `lean_proof` task is below that tier (all at or above it, or only documentation), since init refuses it. Take every figure from the MONEY block of the review screen (`gross ceiling`, the model budget, the reserve, what moving up adds). Do not add numbers yourself. The ceiling is the most the run is set up to spend.
- `tier` (`small`, `standard` or `top`) and `budget_usd` are per-task fields of the spec. Do not set `budget_usd` unless the owner names an amount. Money is a quoted decimal string, `budget_usd: "30.00"`; a bare number is refused. It is that task's model budget. The run adds a 20 percent reserve and the other tasks' budgets, so a $30.00 task with no `escalate_to` gave a $39.20 ceiling: the amount the owner approves is the ceiling on the screen.
- With `--runner local`, a check's `argv` runs with the PATH of the `relay-controller` process. Under `uv run` in a relay checkout that includes relay's own `pytest`, whatever your shell has. In a container it sees only the image's tools.
- Over $25 the review screen says `over the $25 approval line` and exits 1, and submit refuses without `--approve-ceiling AMOUNT` equal to the ceiling. Get a yes that names the amount before you run it.
