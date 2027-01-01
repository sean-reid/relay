# relay

Relay runs coding tasks and Lean proofs that you've already scoped, without you watching. Each task is worked by an agent in a container that can reach only the model, under a budget, and nothing counts as done until separate checks pass.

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

You need [uv](https://docs.astral.sh/uv/), Docker, git, a GitHub remote, an SSH key, a [GitHub CLI](https://cli.github.com) login, an Anthropic API key and a coding agent that can use skills, such as Claude Code.

<!-- x-release-please-start-version -->
```sh
v=0.16.2
uv tool install --python 3.12 "https://github.com/sean-reid/relay/releases/download/v$v/relay_app-$v-py3-none-any.whl"
relay skill install
```
<!-- x-release-please-end -->

To develop relay or use cloud commands, clone it, run `uv sync` and `uv run relay skill install --link`, and put `uv run` before the commands below. The first run builds the images it needs.

## Work the run

In AWS, the run starts by itself. On your own machine, set `RELAY_PROVIDER_API_KEY` and use the run id that `/handoff` gives you:

```sh
relay run RUN --month-limit-usd 20
relay status RUN
relay publish RUN --as owner
```

`--as owner` opens the pull request with your own SSH key and GitHub CLI login. Without it, relay uses a GitHub App if configured, and your login if not. It never merges.

You can also write a handoff yourself. `relay init --help` describes the spec, and [the skill](skills/handoff/SKILL.md) has an example with every step.

## What it can check

| Environment | Checks |
| --- | --- |
| Python 3.12 | pytest, with the packages of a committed lock |
| Go 1.27 | `go build` and `go test` |
| Rust 1.100 | `cargo build` and `cargo test` |
| TypeScript on Node 26 | the project's own test scripts |
| Lean 4.36 with Mathlib | proofs against a fixed statement, and Lean code against its own tests |
| Documents | sections, length, links and quoted sources |

Sandboxes can't download anything, so relay installs a project's dependencies before the run from its committed lock (`uv.lock`, `package-lock.json`, `go.sum` or `Cargo.lock`).

A code check runs the agent's code inside the test process, so code written to cheat could still fool it. Review the pull request before you merge it.

## Run it in AWS

In the cloud, you submit from your laptop and can then turn it off. A worker machine starts when there's work and powers off when it's idle. You follow runs, answer questions and publish from a dashboard.

You need an AWS profile with administrator rights, [OpenTofu](https://opentofu.org), Node and an Anthropic API key. Then, from a clone:

```sh
uv run relay cloud up
```

It asks a few questions, shows everything it will create and what that costs, and waits for your yes. Expect about $6 a month while idle and 7 cents for each hour the worker runs, plus what the models cost.

Already using Terraform or OpenTofu? Run `uv run relay cloud module` instead. Paste the block it prints into your stack, apply it as usual, then run `uv run relay cloud finish`.

| Command | What it does |
| --- | --- |
| `relay cloud up` | Set relay up in your AWS account, or check the install that's there. |
| `relay cloud status` | Show what relay is doing and whether anything needs you. |
| `relay cloud update` | Bring relay in AWS to the commit you have checked out. |
| `relay cloud limit` | Show or change the monthly limit on model spend. |
| `relay cloud down` | Remove relay from your AWS account, with its run history. |
| `relay cloud module` | Get a module block for a Terraform or OpenTofu stack you already have. |
| `relay cloud finish` | Finish the setup after your stack has applied that block. |

Each one explains its options with `--help`.

Agents run in Docker containers on the worker machine. Code that broke out of Docker could use the API key and push to the repositories you allow. Give relay its own key with a monthly limit, and protect your main branches on GitHub.

## License

MIT
