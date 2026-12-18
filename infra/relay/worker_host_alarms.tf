locals {
  worker_metrics_namespace = "relay/Worker"
}

# The worker publishes these each minute while it is up (infra/worker/relay-metrics). A stopped
# worker publishes nothing, which is not a breach. A dead worker's alarms clear; the lifecycle beat
# watches liveness.
resource "aws_cloudwatch_metric_alarm" "worker_memory_low" {
  count = local.worker_count

  alarm_name          = "${var.name_prefix}-worker-memory-low"
  alarm_description   = "The worker has had less than 512 MiB of memory available for three minutes"
  namespace           = local.worker_metrics_namespace
  metric_name         = "MemAvailableBytes"
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 536870912
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.alarm_topic_arn]

  tags = var.tags
}

resource "aws_cloudwatch_metric_alarm" "worker_data_full" {
  count = local.worker_count

  alarm_name          = "${var.name_prefix}-worker-data-full"
  alarm_description   = "The worker's data volume is over 80 percent full"
  namespace           = local.worker_metrics_namespace
  metric_name         = "DataUsedPercent"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.alarm_topic_arn]

  tags = var.tags
}
