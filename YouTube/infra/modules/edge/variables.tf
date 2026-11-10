variable "project" { type = string }
variable "public_subnet_ids" { type = list(string) }
variable "alb_sg_id" { type = string }
variable "api_tg_arn" { type = string } # 來自 compute：api target group

# 來自 storage：media bucket（CloudFront OAC origin + bucket policy）
variable "media_bucket_id" { type = string }
variable "media_bucket_arn" { type = string }
variable "media_bucket_regional_domain_name" { type = string }

# PriceClass_200：含亞洲（台灣 / 日本）邊緣節點，排除最貴的南美 / 澳洲
variable "price_class" {
  type    = string
  default = "PriceClass_200"
}

# Rate limiting（per-IP WAF）
variable "waf_rate_limit_api" {
  type        = number
  description = "WAF per-IP 上限（/api/* + /v1/* 路徑，每 5 分鐘）"
  default     = 2000
}
variable "waf_rate_limit_global" {
  type        = number
  description = "WAF per-IP 上限（全域，每 5 分鐘）"
  default     = 6000
}
