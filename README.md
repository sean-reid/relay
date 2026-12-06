# relay

Relay runs work you scoped in a coding-agent session without you watching. You hand it a directory with a brief, acceptance checks and a budget, and it works the tasks and opens a pull request when the checks pass.

## How it works

- A handoff directory (`run.yaml`, a brief, acceptance checks, a budget) is validated and packaged by `agentctl`.
- A worker runs each task as an agent session in a sandbox container, behind a gateway that enforces the task, run and month budgets.
- A task names a route policy (`small-code@1`, `standard-code@1`, `top-code@1`, `grounded-writing@1`) that picks the model tier.
- Separate checks verify each result. Lean proofs are checked against a trusted statement.
- Publishing opens the pull request as a GitHub App.

Environments today are a Python project profile, Lean, Go, Rust, TypeScript, and a generic one for other languages and documents.

## Install

You need [uv](https://docs.astral.sh/uv/) and Docker.

```sh
uv sync
uv run relay-worker images build
```

## Usage

```sh
uv run agentctl prepare HANDOFF
uv run agentctl submit HANDOFF
uv run relay-worker run RUN --month-limit-usd 20
uv run agentctl status RUN
uv run agentctl publish RUN
```

`prepare` validates the handoff and packages it, and nothing leaves your machine. `submit` queues a run in `~/.relay/store`, or in the control API with `--api-url`. `relay-worker run` needs `RELAY_PROVIDER_API_KEY`; `relay-worker loop` works every queued run as a service. `HANDOFF` is your handoff directory, and `RUN` is the id that `submit` prints.

The dashboard starts with `npm run dev` in `dashboard/`.

## Deploy

The cloud deployment is OpenTofu under `infra/`: a control API, the dashboard, and one worker machine that stops when idle and starts when there is work. `scripts/deploy_api.py` and `scripts/deploy_dashboard.py` publish the two services.

## License

MIT
