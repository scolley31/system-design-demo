output "instance_ids" {
  value = aws_instance.cassandra[*].id
}

output "private_ips" {
  value = [for n in local.nodes : n.ip]
}

output "hosts" {
  description = "CASSANDRA_HOSTS（逗號分隔）"
  value       = local.hosts
}

output "hosts_ssm_param" {
  value = aws_ssm_parameter.hosts.name
}
