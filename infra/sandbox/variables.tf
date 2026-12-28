# Defaults describe a HEALTHY sandbox. Each scenario in incidents/scenarios.yaml overrides a few of
# these through a JSON var file (eval/infralens_eval/inject.py). eval/tests checks that every key a
# scenario sets is declared here.

variable "name" {
  type    = string
  default = "infralens-sandbox"
}

variable "region" {
  type    = string
  default = "us-east-2"
}

variable "image_tag" {
  type    = string
  default = "latest"
}

variable "cpu_architecture" {
  type        = string
  default     = "X86_64"
  description = "X86_64 or ARM64; must match the image platform built by scripts/push-image.sh."
}

# ---------- service shape ----------
variable "desired_count" {
  type    = number
  default = 1
}

variable "task_cpu" {
  type    = number
  default = 512
}

variable "task_memory" {
  type    = number
  default = 1024
}

variable "autoscaling_min" {
  type    = number
  default = 1
}

variable "autoscaling_max" {
  type    = number
  default = 4
}

variable "health_check_grace_period" {
  type    = number
  default = 60
}

variable "circuit_breaker" {
  type    = bool
  default = false
}

# ---------- app configuration ----------
variable "app_profile" {
  type        = string
  default     = "p0"
  description = "Comma-separated app profile codes (APP_PROFILE). The eval harness holds the key; scenarios use readable names."
}

variable "app_listen_port" {
  type        = number
  default     = 8080
  description = "PORT env var the app listens on. The container port mapping and target group stay on 8080."
}

variable "work_seconds" {
  type    = number
  default = 0
}

variable "omit_env" {
  type        = list(string)
  default     = []
  description = "Environment variable names to leave out of the task definition."
}

variable "api_key_secret_arn_override" {
  type        = string
  default     = ""
  description = "If set, API_KEY is read from this secret ARN instead of the sandbox's own secret."
}

variable "orders_table_name_override" {
  type        = string
  default     = ""
  description = "If set, ORDERS_TABLE names this table instead of the sandbox's own (incident orders-table-renamed). The task role is granted it too, so the call fails as not found, not access denied."
}

variable "use_legacy_queue" {
  type    = bool
  default = false
}

# ---------- load balancer / network ----------
variable "health_check_path" {
  type    = string
  default = "/health"
}

variable "assign_public_ip" {
  type        = bool
  default     = true
  description = "Give tasks a public IP. The subnets have no NAT gateway or VPC endpoints, so tasks without one cannot reach ECR, Secrets Manager or CloudWatch Logs (incident no-public-ip-pull-fails)."
}

variable "alb_idle_timeout" {
  type    = number
  default = 60
}

variable "allow_alb_to_app" {
  type    = bool
  default = true
}

variable "allowed_ingress_cidr" {
  type        = string
  default     = "0.0.0.0/0"
  description = "Who may reach the ALB on port 80. Narrow to your IP/32 when convenient."
}

# ---------- IAM (execution role) ----------
variable "execution_role_ecr_pull" {
  type        = bool
  default     = true
  description = "Attach AmazonECSTaskExecutionRolePolicy (ECR pull) to the execution role (incident execution-role-cannot-pull detaches it; logs stay allowed)."
}

# ---------- IAM (task role) ----------
variable "task_role_dynamodb_write" {
  type    = bool
  default = true
}

variable "task_role_sqs_send" {
  type    = bool
  default = true
}

# ---------- data ----------
variable "dynamodb_max_write_request_units" {
  type        = number
  default     = null
  description = "On-demand write throughput cap (WRU/s). null = the healthy default, 10000."
}

variable "create_customer_gsi" {
  type    = bool
  default = true
}

variable "queue_visibility_timeout" {
  type    = number
  default = 60
}

variable "max_receive_count" {
  type    = number
  default = 5
}

variable "enable_dlq" {
  type    = bool
  default = true
}

variable "capacity_provider" {
  type        = string
  default     = "FARGATE"
  description = <<-EOT
    FARGATE (on-demand) or FARGATE_SPOT. On-demand is the default so benchmark runs can't mistake a Spot
    interruption for a fault. sandbox-up, inject and restore all run terraform apply, so for Spot set
    TF_VAR_capacity_provider=FARGATE_SPOT in the environment of every one of them, or the next apply moves
    the service back to on-demand.
  EOT
  validation {
    condition     = contains(["FARGATE", "FARGATE_SPOT"], var.capacity_provider)
    error_message = "capacity_provider must be FARGATE or FARGATE_SPOT."
  }
}
