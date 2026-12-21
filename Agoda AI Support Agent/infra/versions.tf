terraform {
  required_version = ">= 1.5"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # 正式版建議用 S3 + DynamoDB 遠端 state（先 bootstrap 一個 bucket/table 再取消註解）。
  # backend "s3" {
  #   bucket         = "agoda-agent-tfstate-<account-id>"
  #   key            = "prod/terraform.tfstate"
  #   region         = "ap-northeast-1"
  #   dynamodb_table = "agoda-agent-tflock"
  #   encrypt        = true
  # }
}
