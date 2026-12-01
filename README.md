# relay

Relay takes work that was scoped in an interactive coding-agent session and runs it unattended. A handoff captures the brief, the task graph, the exact source revision, the acceptance checks, and a budget. Workers on AWS carry it out, a separate verifier checks the result, and a pull request is opened once the declared checks pass on the exact revision that was checked.

It is built for one owner with several projects: general coding in Rust, Go, Python, and TypeScript, Lean proofs against a trusted target, and paper or documentation updates.

## Status

Early. The typed handoff contract is in place: the run manifest, the acceptance checks, task results, audit events, and the state machines that govern a run. So is the core of the model gateway: LiteLLM proxy callbacks that accept only a per-attempt credential, reserve an upper bound before each request, and settle the real cost after it, backed for now by an in-memory ledger and launched in process by `relay-worker`. `agentctl prepare` packages a handoff from a checkout, capturing uncommitted work only when it is selected, and reports what stands in the way of submitting it. Submission stores a bundle and queues its run in a local directory or through the API, and a local controller can carry that run through its tasks with a scripted worker standing in for the model, or with `relay-worker`, which runs each attempt as an agent session in a container behind that gateway; the dashboard in `dashboard/` has its shell, login, Runs, Run detail, Budget, and Decisions screens and deploys from CI when a merge to main changes it.

## Install

Requires [uv](https://docs.astral.sh/uv/).

```sh
uv sync
```

## Usage

Validate a handoff manifest and the acceptance checks it names:

```sh
uv run relay-schema validate fixtures/handoffs/finite-model-demo/run.yaml
```

JSON Schemas for the manifests, results, leases, and events are published under `schemas/`. They describe shape only; rules that span fields, such as budget sums and dependency cycles, are enforced by `validate`. Regenerate them after changing a contract:

```sh
uv run relay-schema export schemas
```

## License

MIT
