# The single quiz the project plays. quizId matches the api.yaml examples.

locals {
  seed_quiz_id         = "cs6650-week1"
  seed_quiz_time_limit = 20

  seed_questions = [
    {
      text         = "Which property does a quorum read/write overlap guarantee?"
      options      = ["Atomicity", "Quorum intersection", "Durability", "Isolation"]
      correctIndex = 1
    },
    {
      text         = "What does the 'P' in CAP stand for?"
      options      = ["Persistence", "Performance", "Partition tolerance", "Parallelism"]
      correctIndex = 2
    },
    {
      text         = "Which component spreads incoming requests across servers?"
      options      = ["A load balancer", "A DNS cache", "A message broker", "A garbage collector"]
      correctIndex = 0
    },
  ]

  # Same shape as the Question schema in api.yaml, in DynamoDB's attribute format.
  seed_questions_attr = [for q in local.seed_questions : {
    M = {
      text         = { S = q.text }
      options      = { L = [for o in q.options : { S = o }] }
      correctIndex = { N = tostring(q.correctIndex) }
      timeLimitSec = { N = tostring(local.seed_quiz_time_limit) }
    }
  }]
}

resource "aws_dynamodb_table_item" "seed_quiz" {
  count      = var.seed_quiz ? 1 : 0
  table_name = aws_dynamodb_table.quizzes.name
  hash_key   = aws_dynamodb_table.quizzes.hash_key

  item = jsonencode({
    quizId              = { S = local.seed_quiz_id }
    title               = { S = "Distributed Systems Basics" }
    questionCount       = { N = tostring(length(local.seed_questions)) }
    defaultTimeLimitSec = { N = tostring(local.seed_quiz_time_limit) }
    questions           = { L = local.seed_questions_attr }
    createdAt           = { N = "1764000000" }
  })
}
