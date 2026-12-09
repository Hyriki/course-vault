resource "aws_cloudwatch_log_metric_filter" "token_invalid" {
  name           = "${var.name}-token-invalid"
  log_group_name = aws_cloudwatch_log_group.svc["crawler"].name
  pattern        = "{ $.event = \"token_invalid\" }"
  metric_transformation {
    name      = "TokenInvalid"
    namespace = "CourseVault"
    value     = "1"
  }
}

resource "aws_cloudwatch_log_metric_filter" "archived" {
  name           = "${var.name}-files-archived"
  log_group_name = aws_cloudwatch_log_group.svc["downloader"].name
  pattern        = "{ $.event = \"file_archived\" && $.duplicate IS FALSE }"
  metric_transformation {
    name      = "FilesArchived"
    namespace = "CourseVault"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "dlq" {
  for_each            = { download = aws_sqs_queue.download_dlq.name, process = aws_sqs_queue.process_dlq.name }
  alarm_name          = "${var.name}-${each.key}-dlq-not-empty"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = each.value }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  alarm_actions       = [aws_sns_topic.events.arn]
}

resource "aws_cloudwatch_metric_alarm" "token" {
  alarm_name          = "${var.name}-moodle-token-invalid"
  namespace           = "CourseVault"
  metric_name         = "TokenInvalid"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.events.arn]
}

resource "aws_cloudwatch_metric_alarm" "web_5xx" {
  alarm_name          = "${var.name}-web-5xx"
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_Target_5XX_Count"
  dimensions          = { LoadBalancer = aws_lb.web.arn_suffix }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.events.arn]
}

resource "aws_cloudwatch_dashboard" "main" {
  dashboard_name = var.name
  dashboard_body = jsonencode({ widgets = [
    { type = "metric", x = 0, y = 0, width = 12, height = 6, properties = {
      title = "Download queue vs running downloader tasks", region = var.region, stat = "Maximum", period = 60,
      metrics = [
        ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.download.name],
        ["ECS/ContainerInsights", "RunningTaskCount", "ClusterName", aws_ecs_cluster.main.name, "ServiceName", "downloader", { yAxis = "right" }],
    ] } },
    { type = "metric", x = 12, y = 0, width = 12, height = 6, properties = {
      title = "Media queue vs running media tasks", region = var.region, stat = "Maximum", period = 60,
      metrics = [
        ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.process.name],
        ["ECS/ContainerInsights", "RunningTaskCount", "ClusterName", aws_ecs_cluster.main.name, "ServiceName", "media", { yAxis = "right" }],
    ] } },
    { type = "metric", x = 0, y = 6, width = 12, height = 6, properties = {
      title = "Files archived", region = var.region, stat = "Sum", period = 300,
    metrics = [["CourseVault", "FilesArchived"]] } },
    { type = "metric", x = 12, y = 6, width = 12, height = 6, properties = {
      title = "Web: requests, latency, tasks", region = var.region, period = 60,
      metrics = [
        ["AWS/ApplicationELB", "RequestCount", "LoadBalancer", aws_lb.web.arn_suffix, { stat = "Sum" }],
        ["AWS/ApplicationELB", "TargetResponseTime", "LoadBalancer", aws_lb.web.arn_suffix, { stat = "p95", yAxis = "right" }],
        ["ECS/ContainerInsights", "RunningTaskCount", "ClusterName", aws_ecs_cluster.main.name, "ServiceName", "web", { stat = "Maximum" }],
    ] } },
    { type = "metric", x = 0, y = 18, width = 24, height = 6, properties = {
      title = "Stream service: requests, bytes out, tasks", region = var.region, period = 60,
      metrics = [
        ["AWS/ApplicationELB", "RequestCount", "TargetGroup", aws_lb_target_group.stream.arn_suffix, "LoadBalancer", aws_lb.web.arn_suffix, { stat = "Sum" }],
        ["AWS/ApplicationELB", "ProcessedBytes", "LoadBalancer", aws_lb.web.arn_suffix, { stat = "Sum", yAxis = "right" }],
        ["ECS/ContainerInsights", "RunningTaskCount", "ClusterName", aws_ecs_cluster.main.name, "ServiceName", "stream", { stat = "Maximum" }],
    ] } },
    { type = "log", x = 0, y = 12, width = 24, height = 6, properties = {
      title = "Crawler runs", region = var.region,
    query = "SOURCE '${aws_cloudwatch_log_group.svc["crawler"].name}' | filter event = 'scan_finished' | fields @timestamp, courses, new, changed, removed, skipped, seconds | sort @timestamp desc | limit 20" } },
  ] })
}

resource "aws_budgets_budget" "monthly" {
  name         = "${var.name}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  cost_filter {
    name   = "TagKeyValue"
    values = ["user:Project$coursevault"]
  }
  dynamic "notification" {
    for_each = var.notify_email == "" ? [] : [80, 100]
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.notify_email]
    }
  }
}
