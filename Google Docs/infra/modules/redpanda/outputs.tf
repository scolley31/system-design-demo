output "instance_id" {
  value = aws_instance.redpanda[0].id
}

output "private_ip" {
  value = local.private_ip
}

output "bootstrap" {
  description = "KAFKA_BOOTSTRAP"
  value       = local.bootstrap
}

output "bootstrap_ssm_param" {
  value = aws_ssm_parameter.bootstrap.name
}
