"""The moved blocks the old-address state is built from."""

from old_addresses import parse

PLAIN = "moved {\n  from = aws_s3_bucket.a\n  to   = module.relay.aws_s3_bucket.a\n}\n"
KEYED = (
    'moved {\n  from = aws_s3_bucket_lifecycle_configuration.both["a"]\n'
    "  to   = module.relay.aws_s3_bucket_lifecycle_configuration.a\n}\n"
)
UNKEYED = (
    "moved {\n  from = aws_s3_bucket_lifecycle_configuration.a\n"
    "  to   = module.relay.aws_s3_bucket_lifecycle_configuration.a\n}\n"
)
KEY = ("aws_s3_bucket_lifecycle_configuration", "a")


def test_a_block_in_a_comment_is_not_read() -> None:
    commented = "# " + PLAIN.replace("\n", "\n# ") + "\n// moved { from = x.y\n"
    commented += "/* moved {\n  from = z.w\n  to = module.relay.z.w\n} */\n"
    assert parse(commented + PLAIN) == {("aws_s3_bucket", "a"): ("aws_s3_bucket", "a", None)}


def test_the_keyed_block_wins_whichever_comes_first() -> None:
    both = ("aws_s3_bucket_lifecycle_configuration", "both", "a")
    assert parse(UNKEYED + KEYED)[KEY] == both
    assert parse(KEYED + UNKEYED)[KEY] == both


def test_a_comment_marker_inside_a_quoted_key_is_not_a_comment() -> None:
    block = (
        'moved {\n  from = aws_s3_bucket.both["a//b#c"]\n  to   = module.relay.aws_s3_bucket.a\n}\n'
    )
    assert parse(block) == {("aws_s3_bucket", "a"): ("aws_s3_bucket", "both", "a//b#c")}
