# relay

Relay runs coding tasks and Lean proofs that you've already scoped, without you watching. Each task is worked by an agent in a sealed container, under a budget, and nothing counts as done until separate checks pass.

**[seanre.id/relay](https://seanre.id/relay/)** explains the design, with diagrams and screenshots.

<picture>
  <source media="(max-width: 600px)" srcset="site/images/run-diagram-phone.svg">
  <img src="site/images/run-diagram.svg" alt="You submit a handoff. For each task, an agent works in a sandbox and its commit goes to checks in fresh containers. A failed check goes back to the agent. When every task has passed, all the checks run on the combined result, except an unchanged Lean proof that passed, and you get a pull request to review and merge.">
</picture>

## Hand off a plan

Design a change with your coding agent, as you normally would. When you're happy with the plan, type:

```
/handoff
```

It splits the plan into tasks, writes the brief and the checks, and shows you what will run and the most it can cost. Nothing is submitted until you say yes.

## Install

You need [uv](https://docs.astral.sh/uv/), Docker, git, a model provider API key and a coding agent that can use skills, such as Claude Code.

```sh
git clone https://github.com/sean-reid/relay
cd relay
uv sync
uv run relay-worker images build
mkdir -p ~/.claude/skills
ln -s "$PWD/skills/handoff" ~/.claude/skills/
```

The last line links the skill to this checkout, so keep the folder where it is. The Lean image is the slow one to build, because it includes all of Mathlib.

## Work the run

In AWS, the run starts by itself. On your own machine, set `RELAY_PROVIDER_API_KEY` and use the run id that `/handoff` gives you, from the relay folder:

```sh
uv run relay-worker run RUN --month-limit-usd 20
uv run agentctl status RUN
uv run agentctl publish RUN --as owner
```

`--as owner` opens the pull request with your own SSH key and GitHub CLI login. Without it, relay publishes as a GitHub App. It never merges.

You can also write a handoff yourself. `uv run agentctl init --help` describes the spec, and [the skill](skills/handoff/SKILL.md) has an example with every step.

## What it can check

| Environment | Checks |
| --- | --- |
| Python 3.12 | pytest, with the packages of a committed lock |
| Go 1.27 | `go build` and `go test` |
| Rust 1.100 | `cargo build` and `cargo test` |
| TypeScript on Node 26 | the project's own test scripts |
| Lean 4.36 with Mathlib | proofs against a fixed statement |
| Documents | sections, length, links and quoted sources |

Sandboxes can't download anything, so dependencies have to be committed with the project, or locked in a `uv.lock` for Python.

A code check runs the agent's code inside the test process, so code written to cheat could still fool it. Review the pull request before you merge it.

## Run it in AWS

In the cloud, you submit from your laptop and can then turn it off. A worker machine starts when there's work and powers off when it's idle. You follow runs, answer questions and publish from a dashboard.

The deployment is [OpenTofu](https://opentofu.org): `infra/bootstrap` makes the state bucket and `infra/platform` makes the rest. The worker machine is off until you set `worker_enabled`. Each setting is described in `infra/relay/variables.tf`.

## License

MIT
