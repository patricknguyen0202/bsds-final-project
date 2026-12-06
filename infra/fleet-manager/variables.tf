variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "name" {
  description = "Prefix for resource names. Must match infra/game-servers."
  type        = string
  default     = "quiz"
}

variable "lab_role_arn" {
  description = "IAM role for the Lambda. Learner Lab cannot create roles; null looks up LabRole."
  type        = string
  default     = null
}

variable "asg_name" {
  description = "infra/game-servers output asg_name. null means \"<name>-game-servers\"."
  type        = string
  default     = null
}

variable "enabled" {
  description = "Turns the every-minute schedule off during manual tests (the Lambda stays invokable)."
  type        = bool
  default     = true
}

variable "zip_path" {
  description = "Built by server/scripts/build_fleetmanager.sh."
  type        = string
  default     = "build/fleetmanager.zip"
}

variable "reserved_concurrency" {
  description = "1 keeps runs from overlapping. -1 for none, on accounts whose concurrency limit (10) cannot reserve any."
  type        = number
  default     = 1
}

variable "tables" {
  description = "infra/dynamodb outputs table_names and games_indexes."
  type = object({
    servers         = string
    games           = string
    games_by_server = string
    games_by_status = string
  })
  default = {
    servers         = "Servers"
    games           = "Games"
    games_by_server = "ServerIdIndex"
    games_by_status = "StatusCreatedAtIndex"
  }
}

variable "settings" {
  description = "specs/fleet-manager.yaml `configuration`. Seconds unless named otherwise."
  type = object({
    spare_servers          = optional(number, 1)
    max_servers            = optional(number, 0)
    heartbeat_dead_sec     = optional(number, 30)
    boot_timeout_sec       = optional(number, 600)
    empty_before_drain_sec = optional(number, 600)
    claim_timeout_sec      = optional(number, 600)
    scale_in_per_run       = optional(number, 1)
    terminal_ttl_sec       = optional(number, 604800)
    dry_run                = optional(bool, false)
  })
  default = {}
}

variable "log_retention_days" {
  type    = number
  default = 7
}
