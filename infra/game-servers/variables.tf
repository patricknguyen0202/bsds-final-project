variable "aws_region" {
  description = "Region for everything (api.yaml uses us-east-1)."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Prefix for resource names."
  type        = string
  default     = "quiz"
}

# ---------------- network ----------------

variable "vpc_cidr" {
  type    = string
  default = "10.20.0.0/16"
}

variable "az_count" {
  description = "Number of availability zones (one public subnet each). Architecture doc: 2-3."
  type        = number
  default     = 2

  validation {
    condition     = var.az_count >= 2 && var.az_count <= 3
    error_message = "az_count must be 2 or 3."
  }
}

variable "client_cidrs" {
  description = "Who may connect to port 8080. Players connect from anywhere."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "ssh_cidrs" {
  description = "Who may SSH in (port 22). Empty means no SSH; use EC2 Instance Connect or SSM instead."
  type        = list(string)
  default     = []
}

# ---------------- game servers ----------------

variable "image" {
  description = "Game server image in ECR, e.g. 123456789012.dkr.ecr.us-east-1.amazonaws.com/quiz-server:v1"
  type        = string
}

variable "instance_type" {
  description = "t3.large (2 vCPU, 8 GiB) is the target for 30k sockets. Use t3.small for cheap functional runs."
  type        = string
  default     = "t3.large"
}

variable "capacity" {
  description = "Player slots each server advertises in its Servers row (CAPACITY)."
  type        = number
  default     = 32000
}

variable "max_conns" {
  description = "Hard socket limit per server (MAX_CONNS). Upgrades beyond it get 503."
  type        = number
  default     = 33000
}

variable "server_env" {
  description = "Extra environment variables for the container, e.g. DynamoDB table names."
  type        = map(string)
  default     = {}
}

variable "asg_min" {
  type    = number
  default = 1
}

variable "asg_max" {
  description = "Architecture doc: 1-6 during a session (Learner Lab caps EC2 at 9 instances)."
  type        = number
  default     = 6
}

variable "asg_desired" {
  description = "Starting size only. After creation the Fleet Manager owns desired capacity."
  type        = number
  default     = 1
}

variable "instance_profile" {
  description = "Learner Lab cannot create IAM roles, so use the existing LabInstanceProfile."
  type        = string
  default     = "LabInstanceProfile"
}
