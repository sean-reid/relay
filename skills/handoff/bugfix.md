# Bug fixes

The check for a bug fix is a test that reproduces the report. It fails now, and it must fail with the error the report describes.

1. Read the issue or stack trace. Find the line that names the failure: the exception and message, or the wrong value. If the report does not say how to trigger it, ask the owner for the steps. Do not guess a trigger.
2. Write the smallest test that triggers it through the public entry point the report used, and run it against HEAD. Read the whole failure. It must show the reported error, not an import error, a missing fixture or a different assertion.
3. Commit it. A test the worker may not change goes under a protected path. When it fits, hold it out: write the test with a fresh agent that has only `brief.md`, and keep that file in the held-out directory. A held-out test still needs the failure line from step 2, so run it yourself against a copy of the tree.
4. Set `expected_failure` on the check to a regex for the reported error line, as it appears in the output of the run. One line, specific: `KeyError: 'sink'`, not `Error`. A match is searched line by line, so the pattern cannot span lines.

```
  - id: parser-crash
    argv: [pytest, -q, tests/test_parser_crash.py]
    timeout_seconds: 120
    protected_paths: ["tests/**", "pyproject.toml"]
    expected_failure: "KeyError: 'sink'"
```

5. Prove. A check that fails now with another error is `wrong_reason`: `it failed but not for the reported reason`, with the start of its output. For a held-out check prove prints only the exit status, the match count and `matches the reported failure: yes|no`, so fix it by running its file yourself. Review shows `reproduces the reported failure` beside each check that matches.

The worker never sees `expected_failure`. Add a guard (`regression_guard: true`) for the behaviour next to the bug that works today.
