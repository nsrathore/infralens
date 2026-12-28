# Names here are a contract with eval/infralens_eval/inject.py and the scripts.

output "alb_url" {
  value = "http://${aws_lb.main.dns_name}"
}

output "cluster" {
  value = aws_ecs_cluster.main.name
}

output "service" {
  value = aws_ecs_service.api.name
}

output "listener_arn" {
  value = aws_lb_listener.http.arn
}

output "target_group_arn" {
  value = aws_lb_target_group.api.arn
}

output "orders_queue_url" {
  value = aws_sqs_queue.orders.url
}

output "orders_dlq_url" {
  value = aws_sqs_queue.orders_dlq.url
}

output "legacy_queue_url" {
  value = aws_sqs_queue.orders_legacy.url
}

output "orders_table" {
  description = "The real orders table; restore checks that ORDERS_TABLE names it again."
  value       = aws_dynamodb_table.orders.name
}

output "execution_role_arn" {
  description = "Restore checks that this role may pull from ECR again."
  value       = aws_iam_role.execution.arn
}

output "log_group" {
  value = aws_cloudwatch_log_group.api.name
}

output "alarm_names" {
  description = "Every alarm restore waits on; it checks that all of them read OK."
  value = [
    aws_cloudwatch_metric_alarm.alb_5xx.alarm_name,
    aws_cloudwatch_metric_alarm.target_5xx.alarm_name,
    aws_cloudwatch_metric_alarm.unhealthy_targets.alarm_name,
    aws_cloudwatch_metric_alarm.dlq_depth.alarm_name,
    aws_cloudwatch_metric_alarm.queue_age.alarm_name,
  ]
}

output "capacity_provider" {
  description = "Recorded in every result file: Spot interruptions would look like faults."
  value       = var.capacity_provider
}
