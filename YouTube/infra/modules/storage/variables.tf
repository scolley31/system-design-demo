variable "project" { type = string }
variable "ssm_prefix" { type = string }

# raw bucket CORS 允許的 Origin（= CloudFront 網址 + 額外的，例如自訂網域）
variable "cors_allowed_origins" { type = list(string) }

# true：terraform destroy 時連同物件一起刪（demo 方便；正式環境設 false）
variable "force_destroy" {
  type    = bool
  default = true
}
