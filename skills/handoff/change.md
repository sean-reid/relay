# Changes

Use `change: true` when existing code must print or do something different on purpose, so tests that pass today would be wrong afterward. New behavior is a plain code task, where a check that fails now is enough. Work that must not change any output is a refactor. A change is a code task and never also a refactor or a split.

1. Pick the command whose output carries the change. It must print the same text on every run: no timestamps, ids or unpinned ordering. A file the change rewrites goes under `snapshot_files`; stdout is always compared.
2. Make `expected_diff`. Run the command on the base tree, copy the output, edit the copy to what it should print afterward, and run `diff -u --label stdout --label stdout old new`. A snapshot file's section is labeled with its path. It must hold only the lines the owner asked to change. Commit it, or put it in the `held_out` directory at the path `expected_diff` names, and the worker is told only that the check failed. A diff that is not unified, or names another output, is refused.
3. Write the check, then the guards. The candidate passes when its output is the base output with the diff applied, exactly; only a missing final newline is forgiven. A snapshot check takes no `regression_guard`, `expected_failure`, `normalize`, `known_diffs` or `feedback_pattern`. Hold everything that must stay the same with checks marked `regression_guard: true`.

```
tasks:
  - id: beta-tens
    kind: code
    change: true
    goal: Make the beta row print 20, not 2. Leave the other rows alone.
    writable_paths: ["src/report.py"]
    checks: [report-snapshot, rows-guard]
checks:
  - id: report-snapshot
    kind: snapshot
    argv: [python3, src/report.py]
    timeout_seconds: 60
    expected_diff: checks/report.diff
    protected_paths: ["checks/**"]
  - id: rows-guard
    argv: [pytest, -q, tests/test_rows.py]
    timeout_seconds: 120
    protected_paths: ["tests/**", "pyproject.toml"]
    regression_guard: true
```
4. Prove. It runs the command twice on the pinned commit and refuses a check whose outputs differ between the runs, whose diff does not apply, or whose diff changes nothing. A snapshot check on a task with `depends_on` is refused at init, prepare and prove, because the attempt's base includes the other tasks' work. A change whose snapshot passes now is unproven, and no other failing check stands in for it. Review shows `change: N guards, snapshot of K lines, reviewed on acceptance`, or `snapshot held out`.

After every check passes, a reviewer model reads the diff before the work is accepted. It gets a read-only copy of the result, the goal, the brief, the changed files, the diff, and each check as its id and outcome, so a held-out check is pass or fail and nothing more. Its spend is on the task's model budget. It runs on the first of standard, top and small whose model differs from the one that wrote the work, so a standard attempt is reviewed by top. It approves, or rejects with a file, a line and the problem for each finding.

A rejection sends its findings to the next attempt and costs no semantic attempt. On the third rejection the owner is asked to choose `Accept it as it is`, which merges the candidate on the checks it already passed, or `Stop this task`, which fails it. Any other answer goes to the next attempt as a hint, and the count starts over. A review that ends with no verdict never approves; the candidate is checked and reviewed again.

Before submit, tell the owner that a change run is written at schema_version 1.5, and a relay older than that refuses it as a newer format. Update the controller that will run it first.
