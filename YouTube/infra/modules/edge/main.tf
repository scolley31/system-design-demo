terraform {
  required_providers {
    aws = {
      source                = "hashicorp/aws"
      configuration_aliases = [aws.us_east_1] # CLOUDFRONT scope 的 WAF 必須在 us-east-1
    }
  }
}

# ---------- 流量分流 ----------
# 一個 CloudFront distribution、兩個 origin：
#   /v/*   → media bucket（OAC，S3 全私有）：HLS manifest / segment / 縮圖，邊緣快取（= compose 的 nginx proxy_cache）
#   其餘   → 對外 ALB → api ASG（/、/static/*、/v1/*、/api/*、/health），不快取
# 影片「上傳」不經過這裡：瀏覽器拿 presigned URL 直接 PUT 到 S3 regional endpoint（raw bucket 的 CORS 放行本站網域）。
#
# 為什麼沒有 API Gateway：api 只是一般 REST，ALB 已足夠；上傳本體 / 播放本體都不經過 api，
# 經過 api 的只有小 JSON → 不需要 API Gateway 的 10MB payload 限制 / 每 request 計價。

# ---------- Origin verify secret ----------
# ALB 在 public subnet，SG 只放 CloudFront origin-facing prefix list；但該 prefix list 涵蓋
# 「所有人」的 CloudFront，所以再加一道 header 密鑰：只有我們的 distribution 會帶。
resource "random_password" "origin_verify" {
  length  = 32
  special = false
}

# ---------- 對外 ALB（public subnets → api target group）----------
# production：ALB 掛 ACM 憑證 + CloudFront origin 改 https-only（目前 CloudFront → ALB 是明文 HTTP）；
# 或改用 CloudFront VPC origin 直連 internal ALB（ALB 不需要 public IP，也不需要 header 密鑰）。
resource "aws_lb" "this" {
  name                       = "${var.project}-alb"
  internal                   = false
  load_balancer_type         = "application"
  security_groups            = [var.alb_sg_id]
  subnets                    = var.public_subnet_ids
  idle_timeout               = 60
  drop_invalid_header_fields = true
}

# 預設一律 403：沒帶正確 X-Origin-Verify（= 繞過 CloudFront / WAF 直打 ALB）
resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      message_body = "Forbidden"
      status_code  = "403"
    }
  }
}

resource "aws_lb_listener_rule" "from_cloudfront" {
  listener_arn = aws_lb_listener.http.arn
  priority     = 10

  condition {
    http_header {
      http_header_name = "X-Origin-Verify"
      values           = [random_password.origin_verify.result]
    }
  }

  action {
    type             = "forward"
    target_group_arn = var.api_tg_arn
  }
}

# ---------- CloudFront ----------
data "aws_cloudfront_cache_policy" "disabled" {
  name = "Managed-CachingDisabled"
}
# CachingOptimized：TTL 以 origin 的 Cache-Control 為準（min 1s / default 1 天 / max 1 年），cache key 不含 query / header / cookie
#   worker 上傳時設好的：master.m3u8 / index.m3u8 max-age=60、segment / init max-age=31536000 immutable、thumb 1 天
data "aws_cloudfront_cache_policy" "optimized" {
  name = "Managed-CachingOptimized"
}
data "aws_cloudfront_origin_request_policy" "all_viewer_except_host" {
  name = "Managed-AllViewerExceptHostHeader"
}

# OAC：CloudFront 用 SigV4 簽 S3 GetObject；bucket policy 只允許「這個 distribution」讀 v/*
resource "aws_cloudfront_origin_access_control" "media" {
  name                              = "${var.project}-media-oac"
  description                       = "${var.project} media bucket (HLS)"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

# ---------- WAF（per-IP rate limiting，掛 CloudFront）----------
# scope=CLOUDFRONT 的 web ACL 必須建在 us-east-1。
# 一個正在看影片的分頁：每 4 秒一個 video segment + 一個 audio segment（5 分鐘約 150 次 /v/*）；
# 上傳頁每 0.7 秒輪詢 DAG 進度、首頁有處理中影片時每 2 秒刷新 → /v1/* 一個分頁 5 分鐘可達 ~450 次。
resource "aws_wafv2_web_acl" "cf" {
  provider    = aws.us_east_1
  name        = "${var.project}-cf-waf"
  description = "${var.project} per-IP rate limiting"
  scope       = "CLOUDFRONT"

  default_action {
    allow {}
  }

  # Rule 1：/api/* + /v1/* HTTP 端點（metadata、上傳控制面、進度輪詢），較嚴的 per-IP 上限
  rule {
    name     = "api-rate"
    priority = 1
    action {
      block {}
    }
    statement {
      rate_based_statement {
        limit              = var.waf_rate_limit_api
        aggregate_key_type = "IP"
        scope_down_statement {
          or_statement {
            statement {
              byte_match_statement {
                positional_constraint = "STARTS_WITH"
                search_string         = "/api/"
                field_to_match {
                  uri_path {}
                }
                text_transformation {
                  priority = 0
                  type     = "NONE"
                }
              }
            }
            statement {
              byte_match_statement {
                positional_constraint = "STARTS_WITH"
                search_string         = "/v1/"
                field_to_match {
                  uri_path {}
                }
                text_transformation {
                  priority = 0
                  type     = "NONE"
                }
              }
            }
          }
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${var.project}-api-rate"
      sampled_requests_enabled   = true
    }
  }

  # Rule 2：全域 per-IP 上限（含 /v/* segment）
  rule {
    name     = "global-rate"
    priority = 2
    action {
      block {}
    }
    statement {
      rate_based_statement {
        limit              = var.waf_rate_limit_global
        aggregate_key_type = "IP"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${var.project}-global-rate"
      sampled_requests_enabled   = true
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = "${var.project}-cf-waf"
    sampled_requests_enabled   = true
  }
}

resource "aws_cloudfront_distribution" "this" {
  enabled         = true
  comment         = "${var.project} front door (API via ALB + HLS from S3)"
  is_ipv6_enabled = true
  price_class     = var.price_class
  web_acl_id      = aws_wafv2_web_acl.cf.arn

  # Origin 1：對外 ALB（http-only；production 換 ACM + https-only，見上方 ALB 註解）
  origin {
    origin_id   = "alb"
    domain_name = aws_lb.this.dns_name
    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "http-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
    custom_header {
      name  = "X-Origin-Verify"
      value = random_password.origin_verify.result
    }
  }

  # Origin 2：media bucket（OAC）。CloudFront 把 viewer 的路徑原樣當 S3 key：/v/{id}/master.m3u8 → key v/{id}/master.m3u8
  # （compose 的 nginx 是 proxy_pass .../tube-media/v/，效果相同）
  origin {
    origin_id                = "media"
    domain_name              = var.media_bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.media.id
  }

  # 預設 → ALB，關快取，帶全部 header / query / cookie（AllViewerExceptHostHeader）
  default_cache_behavior {
    target_origin_id         = "alb"
    viewer_protocol_policy   = "redirect-to-https"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    cache_policy_id          = data.aws_cloudfront_cache_policy.disabled.id
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.all_viewer_except_host.id
    compress                 = true
  }

  # /v/* → S3（HLS）。不設 origin request policy → 不轉送任何 viewer header / query / cookie 到 S3
  # （播放器 demo 送的 X-Throttle-Bps 只對 compose 的 nginx 有意義，這裡直接丟掉；cache key 也不含它）
  ordered_cache_behavior {
    path_pattern           = "/v/*"
    target_origin_id       = "media"
    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD", "OPTIONS"]
    cached_methods         = ["GET", "HEAD"]
    cache_policy_id        = data.aws_cloudfront_cache_policy.optimized.id
    compress               = true # 只會壓縮文字類（m3u8）；fMP4 segment 不壓
  }

  restrictions {
    geo_restriction { restriction_type = "none" }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }
}

# media bucket policy：只有「這個 distribution」（OAC，aws:SourceArn）能讀 v/*；work/ 中間產物不開放
resource "aws_s3_bucket_policy" "media" {
  bucket = var.media_bucket_id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "CloudFrontOACReadHls"
      Effect    = "Allow"
      Principal = { Service = "cloudfront.amazonaws.com" }
      Action    = "s3:GetObject"
      Resource  = "${var.media_bucket_arn}/v/*"
      Condition = { StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.this.arn } }
    }]
  })
}
