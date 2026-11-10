output "raw_bucket" {
  value = aws_s3_bucket.raw.id
}

output "raw_bucket_arn" {
  value = aws_s3_bucket.raw.arn
}

output "media_bucket" {
  value = aws_s3_bucket.media.id
}

output "media_bucket_arn" {
  value = aws_s3_bucket.media.arn
}

# CloudFront S3 origin（OAC）用 regional domain，避免新 bucket 在 DNS 傳播前被 307 轉址
output "media_bucket_regional_domain_name" {
  value = aws_s3_bucket.media.bucket_regional_domain_name
}

output "queue_url" {
  value = aws_sqs_queue.uploaded.url
}

output "queue_arn" {
  value = aws_sqs_queue.uploaded.arn
}

output "queue_name" {
  value = aws_sqs_queue.uploaded.name
}

output "dlq_name" {
  value = aws_sqs_queue.uploaded_dlq.name
}

output "raw_bucket_ssm_param" {
  value = aws_ssm_parameter.raw_bucket.name
}

output "media_bucket_ssm_param" {
  value = aws_ssm_parameter.media_bucket.name
}

output "sqs_queue_url_ssm_param" {
  value = aws_ssm_parameter.sqs_queue_url.name
}
