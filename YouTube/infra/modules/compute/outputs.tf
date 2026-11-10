output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "ecr_repository_arn" {
  value = aws_ecr_repository.app.arn
}

output "api_tg_arn" {
  value = aws_lb_target_group.api.arn
}

output "api_tg_arn_suffix" {
  value = aws_lb_target_group.api.arn_suffix
}

# { api = "...", worker = "..." }
output "asg_names" {
  value = {
    api    = aws_autoscaling_group.api.name
    worker = aws_autoscaling_group.worker.name
  }
}

output "image_uri_ssm_param" {
  value = aws_ssm_parameter.image_uri.name
}

output "worker_alarm_names" {
  value = [aws_cloudwatch_metric_alarm.worker_backlog.alarm_name, aws_cloudwatch_metric_alarm.worker_idle.alarm_name]
}
