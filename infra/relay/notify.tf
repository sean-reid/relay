resource "aws_sns_topic" "owner" {
  name = "${var.name_prefix}-owner"

  tags = var.tags
}

resource "aws_sns_topic_subscription" "owner_email" {
  topic_arn = aws_sns_topic.owner.arn
  protocol  = "email"
  endpoint  = var.owner_email
}
