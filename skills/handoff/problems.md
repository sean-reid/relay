# When something goes wrong

Step numbers below are the skill's steps.

## Uncommitted changes (prepare)

- A changed tracked file stops prepare: `pass --include PATH to capture them or --exclude PATH to leave them out`. Untracked files are left out silently; only `preflight.md` says `Left out`.
- `--include .env` is refused: `looks like a credential file and is never captured; exclude it`.
- `--include` of real work also needs `--owner-email ADDRESS`, then it changes the pinned commit, so the proof and scoping go stale. Prefer to ask the owner to commit, then start at step 7.

## Docker is missing

Pass `--runner local` only when prove exited 4 because Docker is missing, and to both prove commands. It runs the checks on this machine with its own tools, and the table says so.

## Sign-in on the review screen

For the cloud the line ends one of three ways: `and this shell is signed in`; `and this shell has a login whose access token has expired; submit will refresh it, which review cannot check`; or `but it would stop: REASON`, followed by each unset or unusable setting and, when a login is what is missing, the command that signs in.

## Review exits other than 0

Exit 1 means the owner has something to settle first and the screen says what: a ceiling over the $25 line (the command then carries `--approve-ceiling AMOUNT`), an unproven proof (`--allow-unproven`), or a submit that could not sign in (status `cannot_authenticate`: the owner signs in with the command the screen prints or sets what it names, and you run step 12 again). Exit 2 means no screen: it names the reason (`not current: brief.md changed since prepare`, or the repository is not the handoff's). Fix it and run step 11 and step 12 again.
