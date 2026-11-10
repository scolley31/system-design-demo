locals {
  issuer        = "https://cognito-idp.${var.region}.amazonaws.com/${aws_cognito_user_pool.this.id}"
  hosted_domain = "${aws_cognito_user_pool_domain.this.domain}.auth.${var.region}.amazoncognito.com"
}

# ---------- Cognito User Pool ----------
# 沒有 API Gateway JWT authorizer：api 自己驗 Authorization: Bearer <id token> 的 iss/aud/exp/簽章
# （app/auth.py 的 get_current_user，掛在上傳相關的 /v1/videos* 路由）。
# 開關在 compute 模組的 AUTH_ENABLED（var.auth_enabled），預設 false（Cognito 照建，切 true 即生效）。
resource "aws_cognito_user_pool" "this" {
  name                     = "${var.project}-users"
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]

  password_policy {
    minimum_length    = 8
    require_lowercase = true
    require_numbers   = true
    require_uppercase = true
    require_symbols   = false
  }
}

# 公開 SPA client（無 secret，OAuth2 authorization code + PKCE）
resource "aws_cognito_user_pool_client" "spa" {
  name         = "${var.project}-spa"
  user_pool_id = aws_cognito_user_pool.this.id

  generate_secret                      = false
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  supported_identity_providers         = ["COGNITO"]
  callback_urls                        = [var.cloudfront_url]
  logout_urls                          = [var.cloudfront_url]
  explicit_auth_flows = [
    "ALLOW_USER_SRP_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
  ]
}

# Hosted UI domain（prefix 須全域唯一）
resource "random_string" "domain" {
  length  = 6
  special = false
  upper   = false
}

resource "aws_cognito_user_pool_domain" "this" {
  domain       = "${var.project}-${random_string.domain.result}"
  user_pool_id = aws_cognito_user_pool.this.id
}

# ---------- SSM（api 容器驗 JWT 用；見 app/auth.py）----------
resource "aws_ssm_parameter" "cognito_region" {
  name      = "${var.ssm_prefix}/COGNITO_REGION"
  type      = "String"
  value     = var.region
  overwrite = true
}
resource "aws_ssm_parameter" "cognito_pool" {
  name      = "${var.ssm_prefix}/COGNITO_USER_POOL_ID"
  type      = "String"
  value     = aws_cognito_user_pool.this.id
  overwrite = true
}
resource "aws_ssm_parameter" "cognito_client" {
  name      = "${var.ssm_prefix}/COGNITO_CLIENT_ID"
  type      = "String"
  value     = aws_cognito_user_pool_client.spa.id
  overwrite = true
}
