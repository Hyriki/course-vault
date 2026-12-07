data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Execution role: ECS itself pulls images, writes logs and injects the secrets.
resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = [aws_secretsmanager_secret.moodle.arn, aws_secretsmanager_secret.app.arn]
    }]
  })
}

locals {
  table_arns    = [aws_dynamodb_table.main.arn, "${aws_dynamodb_table.main.arn}/index/*"]
  ddb_read      = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"]
  ddb_write     = ["dynamodb:PutItem", "dynamodb:UpdateItem"]
  sqs_consume   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
  ecs_exec_stmt = { Effect = "Allow", Action = ["ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel"], Resource = "*" }
}

# One task role per component: least privilege.
resource "aws_iam_role" "crawler" {
  name               = "${var.name}-crawler"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "crawler" {
  role = aws_iam_role.crawler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = concat(local.ddb_read, local.ddb_write), Resource = local.table_arns },
      { Effect = "Allow", Action = ["sqs:SendMessage"], Resource = aws_sqs_queue.download.arn },
      { Effect = "Allow", Action = ["sns:Publish"], Resource = aws_sns_topic.events.arn },
      local.ecs_exec_stmt,
    ]
  })
}

resource "aws_iam_role" "downloader" {
  name               = "${var.name}-downloader"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "downloader" {
  role = aws_iam_role.downloader.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = concat(local.ddb_read, local.ddb_write), Resource = local.table_arns },
      { Effect = "Allow", Action = local.sqs_consume, Resource = aws_sqs_queue.download.arn },
      { Effect = "Allow", Action = ["sqs:SendMessage"], Resource = aws_sqs_queue.process.arn },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.archive.arn}/courses/*" },
      { Effect = "Allow", Action = ["sns:Publish"], Resource = aws_sns_topic.events.arn },
      local.ecs_exec_stmt,
    ]
  })
}

resource "aws_iam_role" "media" {
  name               = "${var.name}-media"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "media" {
  role = aws_iam_role.media.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = concat(local.ddb_read, local.ddb_write), Resource = local.table_arns },
      { Effect = "Allow", Action = local.sqs_consume, Resource = aws_sqs_queue.process.arn },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${aws_s3_bucket.archive.arn}/courses/*" },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.archive.arn}/derived/*" },
      local.ecs_exec_stmt,
    ]
  })
}

resource "aws_iam_role" "web" {
  name               = "${var.name}-web"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "web" {
  role = aws_iam_role.web.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = local.ddb_read, Resource = local.table_arns },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${aws_s3_bucket.archive.arn}/*" },
      { Effect = "Allow", Action = ["ecs:RunTask"], Resource = aws_ecs_task_definition.crawler.arn_without_revision },
      { Effect = "Allow", Action = ["iam:PassRole"], Resource = [aws_iam_role.execution.arn, aws_iam_role.crawler.arn] },
      local.ecs_exec_stmt,
    ]
  })
}
