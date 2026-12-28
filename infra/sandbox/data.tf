resource "aws_dynamodb_table" "orders" {
  name         = "infralens-orders"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "order_id"

  attribute {
    name = "order_id"
    type = "S"
  }

  attribute {
    name = "customer_id"
    type = "S"
  }

  # Incident missing-gsi drops this index; GET /customers/{id}/orders depends on it.
  dynamic "global_secondary_index" {
    for_each = var.create_customer_gsi ? [1] : []
    content {
      name            = "by_customer"
      hash_key        = "customer_id"
      projection_type = "ALL"
    }
  }

  # Incident dynamodb-throttling caps on-demand write throughput. The block is always present: dropping it makes
  # the provider send an UpdateTable with nothing in it (ValidationException), so restore could never lift the
  # cap. -1 ("no maximum") is rejected by CreateTable, so the healthy default is a high cap instead: 10,000 WRU/s,
  # far above the sandbox's ~40 requests/s and below the 40,000 per-table on-demand quota.
  on_demand_throughput {
    max_write_request_units = coalesce(var.dynamodb_max_write_request_units, 10000)
  }
}

resource "aws_sqs_queue" "orders_dlq" {
  name                      = "infralens-orders-dlq"
  message_retention_seconds = 86400
}

resource "aws_sqs_queue" "orders" {
  name                       = "infralens-orders"
  visibility_timeout_seconds = var.queue_visibility_timeout
  receive_wait_time_seconds  = 20
}

# A separate resource, not aws_sqs_queue.redrive_policy: that argument is Optional+Computed, so setting it to null
# leaves the old policy on the queue (bench-v1's poison-message-no-dlq ran with one). Destroying this resource
# sends SetQueueAttributes with an empty RedrivePolicy, and restore (enable_dlq = true) puts it back.
resource "aws_sqs_queue_redrive_policy" "orders" {
  count     = var.enable_dlq ? 1 : 0
  queue_url = aws_sqs_queue.orders.id
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.orders_dlq.arn
    maxReceiveCount     = var.max_receive_count
  })
}

# Nothing consumes this queue. Incident wrong-queue-url points the API at it.
resource "aws_sqs_queue" "orders_legacy" {
  name                      = "infralens-orders-legacy"
  message_retention_seconds = 86400
}

resource "random_password" "api_key" {
  length  = 32
  special = false
}

resource "aws_secretsmanager_secret" "api_key" {
  name                    = "infralens/api-key"
  recovery_window_in_days = 0 # allow destroy + recreate every session
}

resource "aws_secretsmanager_secret_version" "api_key" {
  secret_id     = aws_secretsmanager_secret.api_key.id
  secret_string = random_password.api_key.result
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/ecs/${var.name}/api"
  retention_in_days = 3
}
