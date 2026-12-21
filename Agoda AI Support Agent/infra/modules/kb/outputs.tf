output "bucket_name" { value = aws_s3_bucket.kb.id }
output "bucket_arn" { value = aws_s3_bucket.kb.arn }
output "queue_arn" { value = aws_sqs_queue.events.arn }
output "queue_url" { value = aws_sqs_queue.events.url }
output "queue_name" { value = aws_sqs_queue.events.name }
output "dlq_name" { value = aws_sqs_queue.dlq.name }
