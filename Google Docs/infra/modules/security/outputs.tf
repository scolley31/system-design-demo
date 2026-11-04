output "alb_sg_id" {
  value = aws_security_group.alb.id
}

output "gateway_sg_id" {
  value = aws_security_group.gateway.id
}

output "doc_sg_id" {
  value = aws_security_group.doc.id
}

output "viewer_sg_id" {
  value = aws_security_group.viewer.id
}

output "gc_sg_id" {
  value = aws_security_group.gc.id
}

output "etcd_sg_id" {
  value = aws_security_group.etcd.id
}

output "cassandra_sg_id" {
  value = aws_security_group.cassandra.id
}

output "redpanda_sg_id" {
  value = aws_security_group.redpanda.id
}
