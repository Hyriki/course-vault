# ---------- public HTTPS entry point ----------
# CloudFront gives the app an https://<id>.cloudfront.net address with a valid certificate, so no
# domain name or ACM certificate is needed. It does not cache anything (pages and videos are private
# per user); it terminates TLS and forwards every request to the ALB over HTTP with a secret header.
# The ALB only accepts CloudFront's addresses (managed prefix list) and only forwards when that
# header matches, so the ALB's own address cannot be used to bypass HTTPS.
# CloudFront is a global service; Terraform manages it through the same provider/Region as the rest.

resource "random_password" "origin" {
  length  = 32
  special = false
}

data "aws_cloudfront_cache_policy" "disabled" {
  name = "Managed-CachingDisabled"
}

data "aws_cloudfront_origin_request_policy" "all_viewer_except_host" {
  name = "Managed-AllViewerExceptHostHeader"
}

resource "aws_cloudfront_distribution" "app" {
  enabled         = true
  comment         = "${var.name} web + stream"
  price_class     = "PriceClass_200" # includes Asia edge locations (Vietnam traffic)
  is_ipv6_enabled = true
  http_version    = "http2and3"

  origin {
    origin_id   = "alb"
    domain_name = aws_lb.web.dns_name
    custom_header {
      name  = "X-Origin-Verify"
      value = random_password.origin.result
    }
    custom_origin_config {
      http_port                = 80
      https_port               = 443
      origin_protocol_policy   = "http-only"
      origin_ssl_protocols     = ["TLSv1.2"]
      origin_read_timeout      = 60
      origin_keepalive_timeout = 60
    }
  }

  default_cache_behavior {
    target_origin_id         = "alb"
    viewer_protocol_policy   = "redirect-to-https"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    cache_policy_id          = data.aws_cloudfront_cache_policy.disabled.id
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.all_viewer_except_host.id
    compress                 = true
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  aliases = var.domain == "" ? [] : [var.domain]

  # No domain: CloudFront's own *.cloudfront.net certificate. With a domain: the ACM certificate below.
  viewer_certificate {
    cloudfront_default_certificate = var.domain == ""
    acm_certificate_arn            = var.domain == "" ? null : aws_acm_certificate_validation.app[0].certificate_arn
    ssl_support_method             = var.domain == "" ? null : "sni-only"
    minimum_protocol_version       = var.domain == "" ? "TLSv1" : "TLSv1.2_2021"
  }
}
