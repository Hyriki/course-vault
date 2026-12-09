output "web_url" { value = "https://${aws_cloudfront_distribution.app.domain_name}" }
output "archive_bucket" { value = aws_s3_bucket.archive.bucket }
output "cluster" { value = aws_ecs_cluster.main.name }
output "deploy_role_arn" { value = try(aws_iam_role.deploy[0].arn, "") }
output "ecr_repositories" { value = { for k, r in aws_ecr_repository.repo : k => r.repository_url } }
output "dashboard" { value = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards/dashboard/${var.name}" }
