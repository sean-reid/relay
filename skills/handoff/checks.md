# Checks

- Strong: it fails now, uses held-out files, and nothing it runs is the worker's to change.
- Adequate: it fails now, and protected paths cover every file it runs or reads.
- Weak: it fails now, but it runs a file the worker may write, or its command cannot be read (shell syntax, `make`, `npm`, `python -c`), or no file it runs is protected, or its exit status is not 1.
- Guard: a check that passes now, marked `regression_guard: true`, beside a check of the same task that fails now.
- Unproven: it passes now without the guard mark (`passes now, so it proves nothing`; mark it a guard or fix it so it fails), or it failed for the wrong reason: a collection or import error, `the output shows no test ran`, a missing test file, an exit status that is not a test failure. A task takes its weakest proving check's strength.
- Held-out: put the files in a directory beside the spec (`held_out: held-parser`). A file lands in the worker's tree at its path under that directory, and the check's `argv` uses that path. The path must not exist in the commit and no task may write it. With `held_out: held-parser` and an `argv` of `checks/test_parser_edge.py`, the file is `held-parser/checks/test_parser_edge.py`. For a held-out check prove prints the exit status and the number of pattern matches and no test output, so debug it by running its file yourself against a copy of the tree. Exit 2 is a collection error and exit 1 a failing test.
- Feedback pattern: the worker is told only that a held-out check failed plus the text the pattern matches. Match test names, never expected values. A pattern that never matches is a wrong reason.
- Protected paths: when a check lists none, init fills in `tests/**` and the Python config files and warns. A task that may write a protected path warns that its candidate will be refused. Give workers somewhere else to write tests, or none.
- A held-out test written in this conversation shares the design's blind spots. Start a fresh agent with only `brief.md`, ask for tests of the rules the brief states, review what it returns, and hold those out.
