output "table_names" {
  value = { for k, t in aws_dynamodb_table.this : k => t.name }
}

# IAM 用：表 ARN + 其 index（by_created）
output "table_arns" {
  value = [for t in aws_dynamodb_table.this : t.arn]
}

output "table_and_index_arns" {
  value = flatten([for t in aws_dynamodb_table.this : [t.arn, "${t.arn}/index/*"]])
}

output "table_prefix_ssm_param" {
  value = aws_ssm_parameter.table_prefix.name
}
