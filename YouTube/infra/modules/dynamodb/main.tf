# ---------- DynamoDB（app/store.py 的 TABLES；ensure_tables 只在 DynamoDB Local 跑，正式版由這裡建）----------
#   videos  video_id (S)                     GSI by_created：feed (S，常數 "v") + created_at (N)，projection ALL → 首頁最新影片
#   parts   video_id (S) + part_number (N)   可續傳上傳：每個已驗證 part 的 ETag / size
#   tasks   video_id (S) + task (S)          DAG 節點狀態（給 UI 畫進度；真正的編排狀態在 Temporal）
# on-demand（PAY_PER_REQUEST）：demo 流量低、尖峰不可預期 → 不用規劃 RCU/WCU。
# ⚠ by_created 的 partition key 是常數 "v" = 單一熱 partition（GSI 寫入上限約 1,000 WCU/s）；
#   正式版要分桶（feed#0..N，讀的時候 N 路 query 再合併），見 app/store.py 的 FEED_PK 註解。
locals {
  tables = {
    videos = { hash = "video_id", hash_type = "S", range = null, range_type = null }
    parts  = { hash = "video_id", hash_type = "S", range = "part_number", range_type = "N" }
    tasks  = { hash = "video_id", hash_type = "S", range = "task", range_type = "S" }
  }
}

resource "aws_dynamodb_table" "this" {
  for_each     = local.tables
  name         = "${var.table_prefix}${each.key}"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = each.value.hash
  range_key    = each.value.range

  attribute {
    name = each.value.hash
    type = each.value.hash_type
  }

  dynamic "attribute" {
    for_each = each.value.range == null ? [] : [1]
    content {
      name = each.value.range
      type = each.value.range_type
    }
  }

  # videos 的 GSI 欄位
  dynamic "attribute" {
    for_each = each.key == "videos" ? { feed = "S", created_at = "N" } : {}
    content {
      name = attribute.key
      type = attribute.value
    }
  }

  dynamic "global_secondary_index" {
    for_each = each.key == "videos" ? [1] : []
    content {
      name            = "by_created"
      hash_key        = "feed"
      range_key       = "created_at"
      projection_type = "ALL"
    }
  }

  point_in_time_recovery {
    enabled = var.point_in_time_recovery
  }

  deletion_protection_enabled = var.deletion_protection
}

resource "aws_ssm_parameter" "table_prefix" {
  name      = "${var.ssm_prefix}/DYNAMO_TABLE_PREFIX"
  type      = "String"
  value     = var.table_prefix
  overwrite = true
}
