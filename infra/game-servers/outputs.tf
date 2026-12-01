# Read by the Fleet Manager module (ASG name) and by the test tooling.

output "vpc_id" {
  value = aws_vpc.main.id
}

output "public_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "game_server_security_group_id" {
  value = aws_security_group.game_server.id
}

output "asg_name" {
  description = "The Fleet Manager calls SetDesiredCapacity / TerminateInstanceInAutoScalingGroup on this."
  value       = aws_autoscaling_group.game_servers.name
}

output "launch_template_id" {
  value = aws_launch_template.game_server.id
}
