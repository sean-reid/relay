# Lean proof handoffs

Write the statement files, then when the repo at `--repo` already has its `.lake` build, run `lake build` before you commit them. It must succeed with only `declaration uses 'sorry'` warnings; any other error means fixing the statement before you commit. Proofs are the worker's job. With no `.lake`, skip the build: fetching Mathlib takes gigabytes.

- Task shape: `kind: lean_proof`, `proof_file`, `theorem`. No `goal`, `writable_paths` or `checks` are needed. The worker may write only the proof file.
- The proof file must be committed and clean, and the named theorem must still hold `sorry`. Its text at HEAD becomes the trusted statement, kept at `heldout/TASK/trusted/NAME.lean`.
- Init derives four checks per task: `TASK-builds`, `TASK-statement`, `TASK-axioms`, `TASK-kernel`. Only `propext`, `Classical.choice` and `Quot.sound` are allowed as axioms.
- The proof file may be at most 1 MiB, and `set_option` may raise `maxHeartbeats` and `synthInstance.maxHeartbeats` to 10000000, `maxRecDepth` to 200000 and `synthInstance.maxSize` to 2000000; the build check refuses a file above any of them before Lean runs, and naming those options anywhere but in a `set_option` is refused too.
- `prove` runs no Lean. It confirms the proof file and the trusted statement both hold a `sorry`, and reports each check as `not_executed`, `unproven`, with `structure: ok`. Its closing line reads `4 Lean checks were not executed and their structure is in order; the run is their real test` (after `every other check fails as a check;` when the handoff has other checks). `scope` accepts that proof without `--allow-unproven`, and `review` shows the task as unproven and still exits 0. Say so to the owner; the real test is the run.

- A proof that needs a construction (a function, an encoding, a formula built from data): write the construction yourself as definitions in a file the handoff keeps fixed, and check it against what it must mean by evaluating it: `#eval` over many concrete inputs, drawn near the cases where it is true. Then hand off only the lemmas about it, one task per piece.
