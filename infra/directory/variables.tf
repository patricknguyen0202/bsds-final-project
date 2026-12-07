variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "name" {
  description = "Prefix for resource names. Must match infra/fleet-manager."
  type        = string
  default     = "quiz"
}

variable "lab_role_arn" {
  description = "IAM role for the Lambda. Learner Lab cannot create roles; null looks up LabRole."
  type        = string
  default     = null
}

variable "tables" {
  description = "infra/dynamodb output table_names."
  type = object({
    servers = string
    games   = string
    quizzes = string
    results = string
  })
  default = {
    servers = "Servers"
    games   = "Games"
    quizzes = "Quizzes"
    results = "Results"
  }
}

variable "fleet_manager_function_name" {
  description = "infra/fleet-manager output fleet_manager_function_name. null means \"<name>-fleet-manager\"."
  type        = string
  default     = null
}

variable "settings" {
  description = "specs/directory-api.yaml x-runtime.environment. Seconds unless named otherwise."
  type = object({
    heartbeat_fresh_sec         = optional(number, 30)
    claim_timeout_sec           = optional(number, 600)
    max_players_limit           = optional(number, 30000)
    default_max_players         = optional(number, 1000)
    no_capacity_retry_after_sec = optional(number, 60)
  })
  default = {}
}

variable "zip_path" {
  description = "Built by server/scripts/build_directory.sh."
  type        = string
  default     = "build/directory.zip"
}

variable "throttle_rate" {
  description = "Stage throttle, requests per second. Caps spend during load tests."
  type        = number
  default     = 2000
}

variable "throttle_burst" {
  description = "Stage throttle burst."
  type        = number
  default     = 2000
}
