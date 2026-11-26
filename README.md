# relay

Relay takes work that was scoped in an interactive coding-agent session and runs it unattended. A handoff captures the brief, the task graph, the exact source revision, the acceptance checks, and a budget. Workers on AWS carry it out, a separate verifier checks the result, and a pull request merges once the declared checks pass on the exact revision that was checked.

It is built for one owner with several projects: general coding in Rust, Go, Python, and TypeScript, Lean proofs against a trusted target, and paper or documentation updates.

## Status

Early. The typed handoff contract is in place: the run manifest, the acceptance checks, task results, audit events, and the state machines that govern a run. The control plane, the workers, and the dashboard are not built yet, so nothing here runs a job end to end.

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

The JSON Schemas for every contract are published under `schemas/`. Regenerate them after changing a contract:

```sh
uv run relay-schema export schemas
```

## License

MIT
