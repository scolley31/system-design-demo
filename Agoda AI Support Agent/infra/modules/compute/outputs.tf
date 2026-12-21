output "alb_dns_name" { value = aws_lb.this.dns_name }
output "alb_arn_suffix" { value = aws_lb.this.arn_suffix }
output "tg_arn_suffix" { value = aws_lb_target_group.chat.arn_suffix }
output "app_asg_name" { value = aws_autoscaling_group.app.name }
output "ecr_repository_url" { value = aws_ecr_repository.app.repository_url }
output "anthropic_api_key_param" { value = aws_ssm_parameter.anthropic_api_key.name }
