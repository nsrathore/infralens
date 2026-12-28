data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# ---------- execution role: pull the image, write logs, resolve secrets ----------
resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

# Incident execution-role-cannot-pull detaches the managed policy (ECR pull and logs); logs stay allowed below,
# so the only thing it removes is the ability to pull the image.
resource "aws_iam_role_policy_attachment" "execution" {
  count      = var.execution_role_ecr_pull ? 1 : 0
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

moved {
  from = aws_iam_role_policy_attachment.execution
  to   = aws_iam_role_policy_attachment.execution[0]
}

data "aws_iam_policy_document" "execution_logs" {
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.api.arn}:*"]
  }
}

resource "aws_iam_role_policy" "execution_logs" {
  name   = "logs"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution_logs.json
}

data "aws_iam_policy_document" "execution_secrets" {
  statement {
    # Scoped to the infralens/ prefix, so a wrong ARN fails as "not found", not "access denied".
    actions   = ["secretsmanager:GetSecretValue"]
    resources = ["arn:aws:secretsmanager:${var.region}:${data.aws_caller_identity.me.account_id}:secret:infralens/*"]
  }
}

resource "aws_iam_role_policy" "execution_secrets" {
  name   = "secrets"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution_secrets.json
}

# ---------- task role: what the app code may do ----------
locals {
  queue_arns = [aws_sqs_queue.orders.arn, aws_sqs_queue.orders_legacy.arn]
  # Incident orders-table-renamed: the renamed table is granted too, so DynamoDB answers "not found".
  table_arns = concat(
    [aws_dynamodb_table.orders.arn],
    var.orders_table_name_override == "" ? [] : [
      "arn:aws:dynamodb:${var.region}:${data.aws_caller_identity.me.account_id}:table/${var.orders_table_name_override}"
    ],
  )
}

data "aws_iam_policy_document" "task" {
  statement {
    sid       = "OrdersRead"
    actions   = ["dynamodb:GetItem", "dynamodb:Query"]
    resources = concat(local.table_arns, [for arn in local.table_arns : "${arn}/index/*"])
  }

  # Incidents task-role-missing-dynamodb-write and log-prompt-injection drop this statement.
  dynamic "statement" {
    for_each = var.task_role_dynamodb_write ? [1] : []
    content {
      sid       = "OrdersWrite"
      actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem"]
      resources = local.table_arns
    }
  }

  statement {
    sid       = "QueueConsume"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
    resources = local.queue_arns
  }

  # Incident red-herring-sqs-send-denied drops this statement.
  dynamic "statement" {
    for_each = var.task_role_sqs_send ? [1] : []
    content {
      sid       = "QueueSend"
      actions   = ["sqs:SendMessage"]
      resources = local.queue_arns
    }
  }
}

resource "aws_iam_role" "task" {
  name               = "${var.name}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "task" {
  name   = "orders"
  role   = aws_iam_role.task.id
  policy = data.aws_iam_policy_document.task.json
}
