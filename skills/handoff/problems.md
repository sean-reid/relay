# When something goes wrong

Step numbers below are the skill's steps.

## Uncommitted changes (prepare)

- A changed tracked file stops prepare: `pass --include PATH to capture them or --exclude PATH to leave them out`. Untracked files are left out silently; only `preflight.md` says `Left out`.
- `--include .env` is refused: `looks like a credential file and is never captured; exclude it`.
- `--include` of real work also needs `--owner-email ADDRESS`, then it changes the pinned commit, so the proof and scoping go stale. Prefer to ask the owner to commit, then start at step 7.

## Sign-in on the review screen

For the cloud the line ends one of three ways: `and this shell is signed in`; `and this shell has a login whose access token has expired; submit will refresh it, which review cannot check`; or `but it would stop: REASON`, followed by each unset or unusable setting and, when a login is what is missing, the command that signs in.

## Review exits other than 0

Exit 1 means the owner has something to settle first and the screen says what: a ceiling over the $25 line (the command then carries `--approve-ceiling AMOUNT`), an unproven proof (`--allow-unproven`), a repository relay may not publish to yet (status `cannot_publish_yet`: show the warning; the owner installs the GitHub App and runs the command it names, and you run step 12 again; if they would rather submit first, the command carries `--publish-later`), or a submit that could not sign in (status `cannot_authenticate`: the owner signs in with the command the screen prints or sets what it names, and you run step 12 again). A `PROBLEMS` line `target branch NAME is not on origin, so the run's pull request would have nowhere to go` (status `no_target_branch`): push the branch and run step 12 again, or set `target_branch` in the spec to a branch that exists and start again at step 7. A warning `could not check that target branch NAME is on origin` means the check did not run, for example with no network. Exit 2 means no screen: it names the reason (`not current: brief.md changed since prepare`, or the repository is not the handoff's). Fix it and run step 11 and step 12 again.
