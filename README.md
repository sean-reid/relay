# relay

Relay runs coding tasks and Lean proofs that you've already scoped, without you watching. Each task is worked by an agent in a sealed container, under a budget, and nothing counts as done until separate checks pass.

**[seanre.id/relay](https://seanre.id/relay/)** explains the design, with diagrams and screenshots.

<picture>
  <source media="(max-width: 600px)" srcset="site/images/run-diagram-phone.svg">
  <img src="site/images/run-diagram.svg" alt="You submit a handoff. For each task, an agent works in a sandbox and its commit goes to checks in fresh containers. A failed check goes back to the agent. When every task has passed, all the checks run on the combined result, and you get a pull request to review and merge.">
</picture>

## Install

You need [uv](https://docs.astral.sh/uv/), Docker, git and a model provider API key.

```sh
git clone https://github.com/sean-reid/relay
cd relay
uv sync
uv run relay-worker images build
source .venv/bin/activate
```

The last line puts relay's commands on your path. The Lean image is the slow one to build, because it includes all of Mathlib.

## Run a task

Describe the work in a spec, next to a `brief.md` that gives the agent the background:

```yaml
brief: brief.md
tasks:
  - id: slugify
    kind: code
    goal: Make slugify return the title in lower case, with hyphens for spaces.
    writable_paths: ["src/**"]
    checks: [slug-tests]
checks:
  - id: slug-tests
    argv: [python3, -m, pytest, -q, tests/test_slug.py]
    timeout_seconds: 60
    protected_paths: ["tests/**"]
```

Then, from the top of your project's checkout:

```sh
agentctl init ../spec.yaml --out ../handoff   # write the handoff
agentctl prepare ../handoff                   # check it and package your commit
relay-controller prove ../handoff             # show that each check fails today
agentctl review ../handoff                    # see the tasks, the checks and the most it can cost
agentctl submit ../handoff                    # queue it and print the run's id
```

With `RELAY_PROVIDER_API_KEY` set, work the run and open its pull request:

```sh
relay-worker run RUN --month-limit-usd 20
agentctl status RUN
agentctl publish RUN --as owner
```

`--as owner` publishes with your own SSH key and GitHub CLI login. Without it, relay publishes as a GitHub App. It never merges.

`relay-worker loop` keeps working through whatever is queued. Every command explains its options with `--help`.

## What it can check

| Environment | Checks |
| --- | --- |
| Python 3.12 | pytest and the standard library |
| Go 1.27 | `go build` and `go test` |
| Rust 1.100 | `cargo build` and `cargo test` |
| TypeScript on Node 26 | the project's own test scripts |
| Lean 4.36 with Mathlib | proofs against a fixed statement |
| Documents | sections, length, links and quoted sources |

Sandboxes can't download anything, so a project's dependencies have to be committed with it.

A code check runs the agent's code inside the test process, so code written to cheat could still fool it. Review the pull request before you merge it.

## Run it in AWS

In the cloud, you submit from your laptop and can then turn it off. A worker machine starts when there's work and powers off when it's idle. You follow runs, answer questions and publish from a dashboard.

The deployment is [OpenTofu](https://opentofu.org): `infra/bootstrap` makes the state bucket and `infra/platform` makes the rest. The worker machine is off until you set `worker_enabled`. Each setting is described in `infra/platform/variables.tf`.

## License

MIT
