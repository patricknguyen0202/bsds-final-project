# Launch template + Auto Scaling group for the game servers.
#
# The ASG only keeps instances alive and replaces dead ones. It does NOT decide
# how many servers to run: the Fleet Manager Lambda sets desired capacity and
# terminates empty servers itself (architecture doc, "Fleet Manager"). So:
#   - no scaling policies here,
#   - scale-in protection on every instance, so the ASG never picks a server
#     with a live game when desired capacity drops,
#   - Terraform ignores desired_capacity after creation, so `terraform apply`
#     does not undo what the Fleet Manager did.

data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

data "aws_iam_instance_profile" "lab" {
  name = var.instance_profile
}

locals {
  registry = split("/", var.image)[0]
  version  = try(regex(":([^:/]+)$", var.image)[0], "latest") # image tag, reported in /healthz
}

resource "aws_launch_template" "game_server" {
  name_prefix   = "${var.name}-game-server-"
  image_id      = data.aws_ssm_parameter.al2023.value
  instance_type = var.instance_type

  iam_instance_profile {
    name = data.aws_iam_instance_profile.lab.name
  }

  vpc_security_group_ids = [aws_security_group.game_server.id]

  # IMDSv2 only. The server reads its instance ID, public IP and AZ from here
  # at startup. With --network host one hop is enough; 2 leaves room for a
  # bridged container.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  # Detailed (1-minute) CloudWatch metrics, for the capacity and stress tests.
  monitoring {
    enabled = true
  }

  user_data = base64encode(templatefile("${path.module}/user_data.sh.tftpl", {
    region     = var.aws_region
    registry   = local.registry
    image      = var.image
    version    = local.version
    capacity   = var.capacity
    max_conns  = var.max_conns
    server_env = var.server_env
  }))

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${var.name}-game-server", Role = "game-server" }
  }
}

resource "aws_autoscaling_group" "game_servers" {
  name                = "${var.name}-game-servers"
  vpc_zone_identifier = aws_subnet.public[*].id

  min_size         = var.asg_min
  max_size         = var.asg_max
  desired_capacity = var.asg_desired

  # Architecture doc: health check = EC2 status checks. A crashed game server
  # process is caught by the Fleet Manager through missing heartbeats instead.
  health_check_type         = "EC2"
  health_check_grace_period = 120

  protect_from_scale_in = true

  launch_template {
    id      = aws_launch_template.game_server.id
    version = aws_launch_template.game_server.latest_version
  }

  # Group metrics (InService, Pending, Terminating) for the scale-out/in tests.
  enabled_metrics = [
    "GroupDesiredCapacity",
    "GroupInServiceInstances",
    "GroupPendingInstances",
    "GroupTerminatingInstances",
  ]

  tag {
    key                 = "Name"
    value               = "${var.name}-game-server"
    propagate_at_launch = true
  }

  lifecycle {
    ignore_changes = [desired_capacity]
  }
}
