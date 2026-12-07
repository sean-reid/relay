import pytest

from relay_publish.publish import PublishError
from relay_publish.scrub import MAX_SENTENCE, sentence, without_credentials


def said(message: str, hidden: tuple[tuple[str, str], ...] = ()) -> str:
    return sentence(PublishError(message), hidden)


def test_a_message_becomes_one_capitalised_sentence() -> None:
    assert (
        said("git push failed: remote: error\n  refusing to update\n")
        == "Git push failed: remote: error refusing to update."
    )


def test_credentials_in_a_url_are_dropped() -> None:
    problem = said("git ls-remote failed: unable to access https://user:pa55@example.com/o/r.git")
    assert "pa55" not in problem
    assert "https://example.com/o/r.git" in problem


def test_tokens_are_redacted() -> None:
    assert (
        said("denied for ghs_abc123DEF and github_pat_11AAA_bbb and ghp_zzz9")
        == "Denied for [redacted] and [redacted] and [redacted]."
    )


@pytest.mark.parametrize(
    "message",
    [
        "denied: https://example.com/o/r.git?access_token=s3cret&x=1",
        "denied: https://example.com/o/r.git?x=1&token=s3cret",
        "denied: https://example.com/o/r.git?password=s3cret",
    ],
)
def test_a_token_in_a_query_string_is_removed(message: str) -> None:
    problem = said(message)
    assert "s3cret" not in problem
    assert "https://example.com/o/r.git" in problem


def test_a_bare_jwt_and_a_bearer_header_are_removed() -> None:
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"
    problem = said(f"rejected {jwt} and Authorization: Bearer abc.def-123")
    assert "eyJ" not in problem
    assert "abc.def" not in problem


def test_a_long_message_is_cut_at_a_word() -> None:
    problem = said("word " * 200)
    assert len(problem) <= MAX_SENTENCE + 1
    assert problem.endswith("word.")


def test_commit_ids_are_shortened() -> None:
    problem = said(f"the remote has relay/run-1 at {'a1b2c3d4' * 5}, not the run's {'0' * 40}")
    assert problem == "The remote has relay/run-1 at a1b2c3d4, not the run's 00000000."


def test_githubs_reason_for_refusing_a_pull_request_reaches_the_sentence_whole() -> None:
    reason = "GitHub refused to open the pull request (422): body is too long (maximum is 65536 characters)"
    assert said(reason) == reason + "."


def test_a_finished_sentence_is_left_alone() -> None:
    assert said("The branch is taken.") == "The branch is taken."


@pytest.mark.parametrize(
    ("message", "gone"),
    [
        ("fatal: /private/tmp/x/remote.git is bad", "/private"),
        ("error:/Users/me/x/y failed", "/Users"),
        ("could not reach host:/srv/repo.git", "/srv"),
        ("cannot read ~/keys/app.pem", "keys"),
        ("cannot read ~sean/keys/app.pem", "keys"),
        ("cannot read ./local/app.pem and ../x/y", "app.pem"),
        ("cannot open file:///Users/me/repo.git", "Users"),
        ("fatal: '/Users/me/My Work/repo.git' does not appear to be a repository", "My Work"),
        ('fatal: "~/My Work/repo.git" is not a repository', "My Work"),
    ],
)
def test_a_local_path_never_reaches_the_sentence(message: str, gone: str) -> None:
    problem = said(message)
    assert gone not in problem
    assert "[" not in problem
    assert "a local path" in problem


def test_a_url_keeps_its_own_path() -> None:
    problem = said("could not read https://github.com/o/r.git: not found")
    assert "https://github.com/o/r.git" in problem


def test_named_locations_become_nouns_and_never_two_placeholders_side_by_side() -> None:
    work = "/Users/o/My Work"
    where = "/Users/o/My Work/remote.git"
    problem = said(
        f"{where} cannot be used from {work}", ((where, "the remote"), (work, "the work directory"))
    )
    assert "My Work" not in problem
    assert problem == "The remote cannot be used from the work directory."
    twice = said("/a/b /c/d already has a branch")
    assert twice == "A local path already has a branch."


def test_the_key_file_path_is_replaced_by_a_noun_wherever_it_sits() -> None:
    key = "relative-key-dir/app.pem"
    problem = said(f"cannot open {key}: denied", ((key, "the key file"),))
    assert problem == "Cannot open the key file: denied."


def test_a_cloud_key_and_an_api_key_are_redacted_and_the_text_keeps_its_case() -> None:
    key = "AKIAIOSFODNN7EXAMPLE"
    api = "sk-" + "a1" * 12
    assert without_credentials(f"add {key} and {api}, Ok") == "add [redacted] and [redacted], Ok"


def test_an_error_message_keeps_the_strict_bearer_rule() -> None:
    assert said("rejected: bearer auth") == "Rejected: [redacted]."
    assert without_credentials("bearer auth") == "[redacted]"
    assert without_credentials("bearer auth", owner=True) == "bearer auth"
