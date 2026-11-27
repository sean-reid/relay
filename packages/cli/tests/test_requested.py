from relay_cli.publish import PublishError
from relay_cli.requested import MAX_PROBLEM, sentence


def test_a_message_becomes_one_capitalised_sentence() -> None:
    error = PublishError("git push failed: remote: error\n  refusing to update\n")
    assert sentence(error) == "Git push failed: remote: error refusing to update."


def test_credentials_in_a_url_are_dropped() -> None:
    error = PublishError(
        "git ls-remote failed: unable to access https://user:pa55@example.com/o/r.git"
    )
    problem = sentence(error)
    assert "pa55" not in problem
    assert "https://example.com/o/r.git" in problem


def test_tokens_are_redacted() -> None:
    error = PublishError("denied for ghs_abc123DEF and github_pat_11AAA_bbb and ghp_zzz9")
    assert sentence(error) == "Denied for [redacted] and [redacted] and [redacted]."


def test_a_long_message_is_cut_at_a_word() -> None:
    problem = sentence(PublishError("word " * 200))
    assert len(problem) <= MAX_PROBLEM + 1
    assert problem.endswith("word.")


def test_commit_ids_are_shortened() -> None:
    error = PublishError(f"origin has relay/run-1 at {'a1b2c3d4' * 5}, not the run's {'0' * 40}")
    assert sentence(error) == "Origin has relay/run-1 at a1b2c3d4, not the run's 00000000."


def test_a_finished_sentence_is_left_alone() -> None:
    assert sentence(PublishError("The branch is taken.")) == "The branch is taken."


def test_a_local_path_never_reaches_the_sentence() -> None:
    error = PublishError("/var/folders/x/remote.git already has relay/run-1 at a1")
    problem = sentence(error)
    assert "/var" not in problem
    assert "remote.git" not in problem
    assert "relay/run-1" in problem


def test_relative_and_home_paths_are_scrubbed_too() -> None:
    problem = sentence(PublishError("cannot read ~/keys/app.pem and ./local/app.pem and ../x/y"))
    assert "keys" not in problem
    assert "local" not in problem
    assert "x/y" not in problem


def test_the_key_file_path_is_scrubbed_wherever_it_sits() -> None:
    key = "relative-key-dir/app.pem"
    problem = sentence(PublishError(f"cannot open {key}: denied"), (key,))
    assert key not in problem
    assert "[path]" in problem


def test_a_url_keeps_its_own_path() -> None:
    problem = sentence(PublishError("could not read https://github.com/o/r.git: not found"))
    assert "https://github.com/o/r.git" in problem


def test_a_path_with_spaces_is_scrubbed_when_it_is_named() -> None:
    where = "/Users/o/My Work/remote.git"
    problem = sentence(PublishError(f"{where} already has a branch"), (where,))
    assert "My Work" not in problem
