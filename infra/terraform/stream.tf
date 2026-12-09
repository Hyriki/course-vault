# ---------- stream: separate Fargate service for video, behind the same ALB at /stream/* ----------
# Separate from the web service so long-lived video connections never starve page requests,
# and so it scales on its own traffic. Lambda is not used here: ALB->Lambda responses are capped at 1 MB,
# buffered function URLs at 6 MB, streamed responses at 200 MB (2 MB/s after the first 6 MB), and every
# invocation ends at 15 minutes, while one lecture video is hundreds of MB and is watched for an hour.

resource "aws_iam_role" "stream" {
  name               = "${var.name}-stream"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "stream" {
  role = aws_iam_role.stream.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${aws_s3_bucket.archive.arn}/users/*" },
      { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"], Resource = local.table_arns },
      local.ecs_exec_stmt,
    ]
  })
}

resource "aws_cloudwatch_log_group" "stream" {
  name              = "/ecs/${var.name}/stream"
  retention_in_days = 14
}

resource "aws_ecs_task_definition" "stream" {
  family                   = "${var.name}-stream"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.stream.arn
  runtime_platform {
    operating_system_family = local.runtime.operatingSystemFamily
    cpu_architecture        = local.runtime.cpuArchitecture
  }
  container_definitions = jsonencode([{
    name         = "stream"
    image        = local.app_image
    essential    = true
    command      = ["uvicorn", "coursevault.stream:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--workers", "2", "--timeout-keep-alive", "75"]
    portMappings = [{ containerPort = 8080, protocol = "tcp" }]
    environment  = concat(local.common_env, [{ name = "PUBLIC_URL", value = local.public_url }])
    secrets      = local.session_secret
    healthCheck = {
      command  = ["CMD-SHELL", "python -c \"import urllib.request;urllib.request.urlopen('http://localhost:8080/stream/healthz')\""]
      interval = 30
      retries  = 3
      timeout  = 5
    }
    logConfiguration = { logDriver = "awslogs", options = {
    awslogs-group = aws_cloudwatch_log_group.stream.name, awslogs-region = var.region, awslogs-stream-prefix = "stream" } }
  }])
}

resource "aws_lb_target_group" "stream" {
  name                 = "${var.name}-stream"
  port                 = 8080
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = data.aws_vpc.default.id
  deregistration_delay = 60 # let viewers finish the segment they are downloading during scale-in or deploys
  health_check {
    path                = "/stream/healthz"
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener_rule" "stream" {
  listener_arn = aws_lb_listener.http.arn
  priority     = 10
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.stream.arn
  }
  condition {
    path_pattern { values = ["/stream/*"] }
  }
  condition {
    http_header {
      http_header_name = "X-Origin-Verify"
      values           = [random_password.origin.result]
    }
  }
}

resource "aws_ecs_service" "stream" {
  name                   = "stream"
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.stream.arn
  desired_count          = 1
  launch_type            = "FARGATE"
  enable_execute_command = true
  network_configuration {
    subnets          = data.aws_subnets.public.ids
    security_groups  = [aws_security_group.web.id]
    assign_public_ip = true
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.stream.arn
    container_name   = "stream"
    container_port   = 8080
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  lifecycle { ignore_changes = [desired_count] }
  depends_on = [aws_lb_listener_rule.stream]
}

resource "aws_appautoscaling_target" "stream" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.stream.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 1
  max_capacity       = var.stream_max_tasks
}

# HLS players fetch one segment every few seconds, so requests per target tracks viewers well.
resource "aws_appautoscaling_policy" "stream_requests" {
  name               = "${var.name}-stream-requests"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = "ecs"
  resource_id        = aws_appautoscaling_target.stream.resource_id
  scalable_dimension = aws_appautoscaling_target.stream.scalable_dimension
  target_tracking_scaling_policy_configuration {
    target_value       = 300
    scale_in_cooldown  = 300
    scale_out_cooldown = 30
    predefined_metric_specification {
      predefined_metric_type = "ALBRequestCountPerTarget"
      resource_label         = "${aws_lb.web.arn_suffix}/${aws_lb_target_group.stream.arn_suffix}"
    }
  }
}

# Network-heavy, CPU-light: also scale on CPU in case many viewers use range requests on big MP4s.
resource "aws_appautoscaling_policy" "stream_cpu" {
  name               = "${var.name}-stream-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = "ecs"
  resource_id        = aws_appautoscaling_target.stream.resource_id
  scalable_dimension = aws_appautoscaling_target.stream.scalable_dimension
  target_tracking_scaling_policy_configuration {
    target_value       = 60
    scale_in_cooldown  = 300
    scale_out_cooldown = 30
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}
