output "web_url" { value = var.domain == "" ? "https://${aws_cloudfront_distribution.app.domain_name}" : "https://${var.domain}" }
output "cloudfront_domain" { value = aws_cloudfront_distribution.app.domain_name }
output "certificate_arn" { value = try(aws_acm_certificate.app[0].arn, "") }
output "certificate_validation" {
  description = "CNAME to add at your DNS provider so ACM can issue the certificate"
  value = [for o in try(aws_acm_certificate.app[0].domain_validation_options, []) : {
  name = trimsuffix(o.resource_record_name, "."), value = trimsuffix(o.resource_record_value, ".") }]
}
output "archive_bucket" { value = aws_s3_bucket.archive.bucket }
output "cluster" { value = aws_ecs_cluster.main.name }
output "deploy_role_arn" { value = try(aws_iam_role.deploy[0].arn, "") }
output "ecr_repositories" { value = { for k, r in aws_ecr_repository.repo : k => r.repository_url } }
output "dashboard" { value = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards/dashboard/${var.name}" }
