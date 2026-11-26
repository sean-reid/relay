# relay

Relay takes work that was scoped in an interactive coding-agent session and runs it unattended. A handoff captures the brief, the task graph, the exact source revision, the acceptance checks, and a budget. Workers on AWS carry it out, a separate verifier checks the result, and a pull request merges once the declared checks pass on the exact revision that was checked.

It is built for one owner with several projects: general coding in Rust, Go, Python, and TypeScript, Lean proofs against a trusted target, and paper or documentation updates.

## Status

Early. Nothing here runs a job yet; the handoff contract comes first.

## License

MIT
