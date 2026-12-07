# ---------- web: 1..2 tasks on ALB requests per target ----------
resource "aws_appautoscaling_target" "web" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.web.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 1
  max_capacity       = 2
}

resource "aws_appautoscaling_policy" "web_requests" {
  name               = "${var.name}-web-requests"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.web.service_namespace
  resource_id        = aws_appautoscaling_target.web.resource_id
  scalable_dimension = aws_appautoscaling_target.web.scalable_dimension
  target_tracking_scaling_policy_configuration {
    target_value       = 100
    scale_in_cooldown  = 120
    scale_out_cooldown = 30
    predefined_metric_specification {
      predefined_metric_type = "ALBRequestCountPerTarget"
      resource_label         = "${aws_lb.web.arn_suffix}/${aws_lb_target_group.web.arn_suffix}"
    }
  }
}

# ---------- queue workers: 0..N on queue depth (step scaling, scale to zero when empty) ----------
locals {
  queue_workers = {
    downloader = { service = aws_ecs_service.downloader.name, queue = aws_sqs_queue.download.name, max = var.downloader_max_tasks }
    media      = { service = aws_ecs_service.media.name, queue = aws_sqs_queue.process.name, max = var.media_max_tasks }
  }
}

resource "aws_appautoscaling_target" "worker" {
  for_each           = local.queue_workers
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${each.value.service}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 0
  max_capacity       = each.value.max
}

resource "aws_appautoscaling_policy" "worker_out" {
  for_each           = local.queue_workers
  name               = "${var.name}-${each.key}-out"
  policy_type        = "StepScaling"
  service_namespace  = "ecs"
  resource_id        = aws_appautoscaling_target.worker[each.key].resource_id
  scalable_dimension = aws_appautoscaling_target.worker[each.key].scalable_dimension
  step_scaling_policy_configuration {
    adjustment_type         = "ExactCapacity"
    cooldown                = 60
    metric_aggregation_type = "Maximum"
    step_adjustment {
      metric_interval_lower_bound = 0
      metric_interval_upper_bound = 20
      scaling_adjustment          = 1
    }
    step_adjustment {
      metric_interval_lower_bound = 20
      metric_interval_upper_bound = 100
      scaling_adjustment          = min(3, each.value.max)
    }
    step_adjustment {
      metric_interval_lower_bound = 100
      scaling_adjustment          = each.value.max
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "worker_backlog" {
  for_each            = local.queue_workers
  alarm_name          = "${var.name}-${each.key}-backlog"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = each.value.queue }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  alarm_actions       = [aws_appautoscaling_policy.worker_out[each.key].arn]
}

resource "aws_appautoscaling_policy" "worker_in" {
  for_each           = local.queue_workers
  name               = "${var.name}-${each.key}-in"
  policy_type        = "StepScaling"
  service_namespace  = "ecs"
  resource_id        = aws_appautoscaling_target.worker[each.key].resource_id
  scalable_dimension = aws_appautoscaling_target.worker[each.key].scalable_dimension
  step_scaling_policy_configuration {
    adjustment_type         = "ExactCapacity"
    cooldown                = 120
    metric_aggregation_type = "Maximum"
    step_adjustment {
      metric_interval_upper_bound = 0
      scaling_adjustment          = 0
    }
  }
}

# Empty = nothing visible AND nothing in flight for 5 minutes.
resource "aws_cloudwatch_metric_alarm" "worker_idle" {
  for_each            = local.queue_workers
  alarm_name          = "${var.name}-${each.key}-idle"
  evaluation_periods  = 5
  threshold           = 0
  comparison_operator = "LessThanOrEqualToThreshold"
  alarm_actions       = [aws_appautoscaling_policy.worker_in[each.key].arn]
  metric_query {
    id          = "total"
    expression  = "visible + inflight"
    return_data = true
  }
  metric_query {
    id = "visible"
    metric {
      namespace   = "AWS/SQS"
      metric_name = "ApproximateNumberOfMessagesVisible"
      dimensions  = { QueueName = each.value.queue }
      stat        = "Maximum"
      period      = 60
    }
  }
  metric_query {
    id = "inflight"
    metric {
      namespace   = "AWS/SQS"
      metric_name = "ApproximateNumberOfMessagesNotVisible"
      dimensions  = { QueueName = each.value.queue }
      stat        = "Maximum"
      period      = 60
    }
  }
}
