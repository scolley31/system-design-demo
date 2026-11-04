output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "ecr_repository_arn" {
  value = aws_ecr_repository.app.arn
}

output "gateway_tg_arn" {
  value = aws_lb_target_group.gateway.arn
}

output "gateway_tg_arn_suffix" {
  value = aws_lb_target_group.gateway.arn_suffix
}

output "viewer_tg_arn" {
  value = aws_lb_target_group.viewer.arn
}

output "viewer_tg_arn_suffix" {
  value = aws_lb_target_group.viewer.arn_suffix
}

# { gateway = "...", doc = "...", viewer = "...", gc = "..." }
output "asg_names" {
  value = { for k, g in aws_autoscaling_group.app : k => g.name }
}

output "image_uri_ssm_param" {
  value = aws_ssm_parameter.image_uri.name
}
