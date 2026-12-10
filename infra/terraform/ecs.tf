resource "aws_ecs_cluster" "main" {
  name = var.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_cluster_capacity_providers" "main" {
  cluster_name       = aws_ecs_cluster.main.name
  capacity_providers = ["FARGATE", "FARGATE_SPOT"]
  default_capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }
}

resource "aws_cloudwatch_log_group" "svc" {
  for_each          = toset(["web", "crawler", "downloader", "media"])
  name              = "/ecs/${var.name}/${each.key}"
  retention_in_days = 14
}

locals {
  registry  = "${data.aws_caller_identity.me.account_id}.dkr.ecr.${var.region}.amazonaws.com"
  app_image = "${local.registry}/${var.name}-app:${var.image_tag}"
  common_env = [
    { name = "MOODLE_URL", value = var.moodle_url },
    { name = "TABLE_NAME", value = aws_dynamodb_table.main.name },
    { name = "ARCHIVE_BUCKET", value = aws_s3_bucket.archive.bucket },
    { name = "DOWNLOAD_QUEUE_URL", value = aws_sqs_queue.download.url },
    { name = "PROCESS_QUEUE_URL", value = aws_sqs_queue.process.url },
    { name = "TOPIC_ARN", value = aws_sns_topic.events.arn },
    { name = "MAX_FILE_BYTES", value = tostring(var.max_file_bytes) },
    { name = "COURSE_FILTER", value = var.course_filter },
    { name = "USER_SECRET_PREFIX", value = "${var.name}/users/" },
    { name = "ADMIN_USER", value = var.admin_user },
    { name = "MAX_USERS", value = tostring(var.max_users) },
  ]
  session_secret = [{ name = "SESSION_SECRET", valueFrom = aws_secretsmanager_secret.session.arn }]
  # Every address the app is reachable at (for the form-post Origin check).
  public_url = join(",", compact([
  "https://${aws_cloudfront_distribution.app.domain_name}", var.domain == "" ? "" : "https://${var.domain}"]))
  runtime = { operatingSystemFamily = "LINUX", cpuArchitecture = var.cpu_architecture }
}

# ---------- web: long-running service behind the ALB ----------
resource "aws_ecs_task_definition" "web" {
  family                   = "${var.name}-web"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.web.arn
  runtime_platform {
    operating_system_family = local.runtime.operatingSystemFamily
    cpu_architecture        = local.runtime.cpuArchitecture
  }
  container_definitions = jsonencode([{
    name         = "web"
    image        = local.app_image
    essential    = true
    portMappings = [{ containerPort = 8080, protocol = "tcp" }]
    environment = concat(local.common_env, [
      { name = "ECS_CLUSTER", value = aws_ecs_cluster.main.name },
      { name = "CRAWLER_TASK_DEF", value = aws_ecs_task_definition.crawler.arn_without_revision },
      { name = "TASK_SUBNETS", value = join(",", data.aws_subnets.public.ids) },
      { name = "TASK_SECURITY_GROUPS", value = aws_security_group.workers.id },
      { name = "PUBLIC_URL", value = local.public_url },
    ])
    secrets = local.session_secret
    healthCheck = {
      command  = ["CMD-SHELL", "python -c \"import urllib.request;urllib.request.urlopen('http://localhost:8080/healthz')\""]
      interval = 30
      retries  = 3
      timeout  = 5
    }
    logConfiguration = { logDriver = "awslogs", options = {
    awslogs-group = aws_cloudwatch_log_group.svc["web"].name, awslogs-region = var.region, awslogs-stream-prefix = "web" } }
  }])
}

resource "aws_ecs_service" "web" {
  name                   = "web"
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.web.arn
  desired_count          = 1
  launch_type            = "FARGATE"
  enable_execute_command = true
  network_configuration {
    subnets          = data.aws_subnets.public.ids
    security_groups  = [aws_security_group.web.id]
    assign_public_ip = true
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.web.arn
    container_name   = "web"
    container_port   = 8080
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  lifecycle { ignore_changes = [desired_count] }
  depends_on = [aws_lb_listener_rule.web]
}

# ---------- crawler: one-off task, started by the scheduler or "Scan now" ----------
resource "aws_ecs_task_definition" "crawler" {
  family                   = "${var.name}-crawler"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.crawler.arn
  runtime_platform {
    operating_system_family = local.runtime.operatingSystemFamily
    cpu_architecture        = local.runtime.cpuArchitecture
  }
  container_definitions = jsonencode([{
    name      = "crawler"
    image     = local.app_image
    essential = true
    command   = ["python", "-m", "coursevault.crawler"]
    environment = concat(local.common_env, [
      { name = "ECS_CLUSTER", value = aws_ecs_cluster.main.name },
      { name = "DOWNLOADER_SERVICE", value = "downloader" },
      { name = "DOWNLOADER_MAX_TASKS", value = tostring(var.downloader_max_tasks) },
    ])
    logConfiguration = { logDriver = "awslogs", options = {
    awslogs-group = aws_cloudwatch_log_group.svc["crawler"].name, awslogs-region = var.region, awslogs-stream-prefix = "crawler" } }
  }])
}

# ---------- downloader: queue worker on Fargate Spot, 0..N ----------
resource "aws_ecs_task_definition" "downloader" {
  family                   = "${var.name}-downloader"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.downloader.arn
  ephemeral_storage { size_in_gib = 30 }
  runtime_platform {
    operating_system_family = local.runtime.operatingSystemFamily
    cpu_architecture        = local.runtime.cpuArchitecture
  }
  container_definitions = jsonencode([{
    name        = "downloader"
    image       = local.app_image
    essential   = true
    command     = ["python", "-m", "coursevault.downloader"]
    environment = concat(local.common_env, [{ name = "DOWNLOAD_CONCURRENCY", value = tostring(var.download_concurrency) }])
    stopTimeout = 120 # time to finish or hand back the current file on scale-in / Spot interruption
    logConfiguration = { logDriver = "awslogs", options = {
    awslogs-group = aws_cloudwatch_log_group.svc["downloader"].name, awslogs-region = var.region, awslogs-stream-prefix = "downloader" } }
  }])
}

resource "aws_ecs_service" "downloader" {
  name                   = "downloader"
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.downloader.arn
  desired_count          = 0
  enable_execute_command = true
  capacity_provider_strategy {
    capacity_provider = "FARGATE_SPOT"
    weight            = 1
  }
  network_configuration {
    subnets          = data.aws_subnets.public.ids
    security_groups  = [aws_security_group.workers.id]
    assign_public_ip = true
  }
  lifecycle { ignore_changes = [desired_count] }
  depends_on = [aws_ecs_cluster_capacity_providers.main]
}

# ---------- media processor: ffmpeg / pdftotext, big disk, 0..N ----------
resource "aws_ecs_task_definition" "media" {
  family                   = "${var.name}-media"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 2048
  memory                   = 4096
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.media.arn
  ephemeral_storage { size_in_gib = var.media_ephemeral_gib }
  runtime_platform {
    operating_system_family = local.runtime.operatingSystemFamily
    cpu_architecture        = local.runtime.cpuArchitecture
  }
  container_definitions = jsonencode([{
    name        = "media"
    image       = "${local.registry}/${var.name}-media:${var.image_tag}"
    essential   = true
    environment = local.common_env
    stopTimeout = 120
    logConfiguration = { logDriver = "awslogs", options = {
    awslogs-group = aws_cloudwatch_log_group.svc["media"].name, awslogs-region = var.region, awslogs-stream-prefix = "media" } }
  }])
}

resource "aws_ecs_service" "media" {
  name                   = "media"
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.media.arn
  desired_count          = 0
  enable_execute_command = true
  capacity_provider_strategy {
    capacity_provider = "FARGATE_SPOT"
    weight            = 1
  }
  network_configuration {
    subnets          = data.aws_subnets.public.ids
    security_groups  = [aws_security_group.workers.id]
    assign_public_ip = true
  }
  lifecycle { ignore_changes = [desired_count] }
  depends_on = [aws_ecs_cluster_capacity_providers.main]
}
