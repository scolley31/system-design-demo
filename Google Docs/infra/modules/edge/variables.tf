variable "project" { type = string }
variable "public_subnet_ids" { type = list(string) }
variable "alb_sg_id" { type = string }
variable "gateway_tg_arn" { type = string } # 來自 compute：gateway target group（預設 rule）
variable "viewer_tg_arn" { type = string }  # 來自 compute：viewer target group（/view/*）

# Rate limiting（per-IP WAF）
variable "waf_rate_limit_api" {
  type        = number
  description = "WAF per-IP 上限（/api/* + /v1/* 路徑，每 5 分鐘）"
  default     = 1000
}
variable "waf_rate_limit_global" {
  type        = number
  description = "WAF per-IP 上限（全域，每 5 分鐘）"
  default     = 3000
}
