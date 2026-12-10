# ---------- optional custom domain, e.g. vault.example.net (DNS can be at any registrar) ----------
# CloudFront only accepts certificates from ACM in us-east-1. That is the one resource made outside the
# project's Region; the project's SCP allows acm:* in us-east-1 for exactly this. It is a free public
# certificate, DNS-validated, renewed by ACM automatically while the validation CNAME stays in DNS.
#
# ./coursevault up --domain <name> creates the certificate first, prints the validation CNAME for your
# registrar, waits until ACM has issued it, and only then attaches the domain to CloudFront.

provider "aws" {
  alias  = "us_east_1"
  region = "us-east-1"
  default_tags { tags = { Project = "coursevault" } }
}

resource "aws_acm_certificate" "app" {
  count             = var.domain == "" ? 0 : 1
  provider          = aws.us_east_1
  domain_name       = var.domain
  validation_method = "DNS"
  lifecycle { create_before_destroy = true }
}

resource "aws_acm_certificate_validation" "app" {
  count           = var.domain == "" ? 0 : 1
  provider        = aws.us_east_1
  certificate_arn = aws_acm_certificate.app[0].arn
  timeouts { create = "75m" }
}
