variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "name" {
  description = "Prefix for resource names. Must match infra/game-servers."
  type        = string
  default     = "quiz"
}

variable "asg_name" {
  description = "Game server Auto Scaling group. Defaults to the one infra/game-servers creates."
  type        = string
  default     = null
}

variable "lambda_role" {
  description = "IAM role for the Lambda. Learner Lab cannot create roles, so use LabRole."
  type        = string
  default     = "LabRole"
}

variable "zip_path" {
  description = "Built by server/scripts/build_fleetmanager.sh."
  type        = string
  default     = "build/fleetmanager.zip"
}

variable "schedule" {
  type    = string
  default = "rate(1 minute)"
}

variable "reserved_concurrency" {
  description = "1 keeps runs from overlapping. -1 removes the limit (use it if the account's concurrency quota rejects 1)."
  type        = number
  default     = 1
}

variable "spare_servers" {
  description = "K: empty servers kept ready for new games."
  type        = number
  default     = 1
}

variable "thresholds_sec" {
  description = "fresh: heartbeat age for placement; dead: age to declare DEAD; claim_timeout: unclaimed game expiry; empty_grace: empty time before scale-in; boot_grace: time to register before replacement."
  type = object({
    fresh         = number
    dead          = number
    claim_timeout = number
    empty_grace   = number
    boot_grace    = number
  })
  default = {
    fresh         = 30
    dead          = 60
    claim_timeout = 600
    empty_grace   = 600
    boot_grace    = 600
  }
}

variable "servers_table" {
  type    = string
  default = "Servers"
}

variable "games_table" {
  type    = string
  default = "Games"
}

variable "log_retention_days" {
  type    = number
  default = 7
}
