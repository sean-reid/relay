# Refactors

The bar for a refactor is that behavior does not change. Record what the code does now, at the pinned commit, and replay it against the worker's result. Set `refactor: true` on the task.

1. Pick the public functions or commands whose behavior must hold, and inputs that exercise them: ordinary cases, edge cases, every error path. Skip internals the refactor may rename.
2. Write a recorder: a script that runs each function on each input and writes the inputs and outputs, exceptions included, to a golden file. Run it against HEAD, outside the tree. Read the golden file. A timestamp, a path, a process id or a random value in it will differ on every replay; note each one.
3. Write the replay test, marked `regression_guard: true`. It runs the recorded calls in a subprocess and compares in the parent, so worker code cannot exit 0 or patch the comparison, and it fails when the subprocess does not finish or prints no result. It compares each result with the golden file line by line. Put the test and the golden file inside the held-out directory, so the worker cannot read the answers, and list the directory they land in under `protected_paths`.
4. Set `normalize` on the check to regexes that cut out the varying parts, such as `\d\d:\d\d:\d\d`. The check's process reads them as a JSON list in `RELAY_NORMALIZE`, and the replay applies them to the recorded and the replayed text before it compares. Set `known_diffs` to regexes for lines the owner has agreed may differ; the replay drops lines that match from both sides. Read `RELAY_KNOWN_DIFFS` the same way, and treat a missing variable as an empty list. The patterns are Python regexes, so apply them with Python's `re`. A pattern that matches the empty string, or every line of the golden file, makes prepare warn.

```
tasks:
  - id: report
    kind: code
    refactor: true
    goal: Split summary into smaller functions without changing what it returns.
    writable_paths: ["src/**"]
    checks: [report-replay]
checks:
  - id: report-replay
    argv: [python3, checks/replay.py]
    timeout_seconds: 120
    held_out: held-replay
    protected_paths: ["checks/**"]
    regression_guard: true
    normalize: ['\d\d:\d\d:\d\d']
    known_diffs: ['^pid: ']
```

5. Prove. The replay passes now, so it is a guard, and a refactor held by guards alone grades `guard` with `behavior held by N regression guards`. A task with the flag and no guard is unproven, and so is a guard that fails now. Without the flag, a task of guards alone is refused. Review shows `refactor: behavior held by N guards` on the task.

A worker that finds a difference it cannot avoid asks a question. The owner answers it, you record again at the same commit with the new `normalize` or `known_diffs`, and you prove, scope and prepare again.
