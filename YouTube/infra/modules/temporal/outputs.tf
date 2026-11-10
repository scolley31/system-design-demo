output "instance_id" {
  value = aws_instance.temporal.id
}

output "private_ip" {
  value = local.private_ip
}

output "temporal_address" {
  value = local.temporal_address
}

output "temporal_address_ssm_param" {
  value = aws_ssm_parameter.temporal_address.name
}

output "db_instance_id" {
  value = aws_db_instance.this.identifier
}

output "db_endpoint" {
  value = aws_db_instance.this.address
}
