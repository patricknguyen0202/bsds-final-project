variable "aws_region" {
  description = "Region for everything (api.yaml uses us-east-1)."
  type        = string
  default     = "us-east-1"
}

variable "seed_quiz" {
  description = "Insert the 3-question quiz (cs6650-week1) so POST /games has something to play."
  type        = bool
  default     = true
}
