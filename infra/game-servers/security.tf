# Game server security group: clients reach port 8080 (/ws and /healthz);
# nothing else comes in unless ssh_cidrs is set. All outbound traffic is
# allowed so servers can pull from ECR and write to DynamoDB.

resource "aws_security_group" "game_server" {
  name        = "${var.name}-game-server"
  description = "Game servers: WebSocket and health on 8080"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-game-server" }
}

resource "aws_vpc_security_group_ingress_rule" "game_port" {
  for_each = toset(var.client_cidrs)

  security_group_id = aws_security_group.game_server.id
  description       = "WebSocket /ws and /healthz"
  cidr_ipv4         = each.value
  ip_protocol       = "tcp"
  from_port         = 8080
  to_port           = 8080
}

resource "aws_vpc_security_group_ingress_rule" "ssh" {
  for_each = toset(var.ssh_cidrs)

  security_group_id = aws_security_group.game_server.id
  description       = "SSH for debugging"
  cidr_ipv4         = each.value
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.game_server.id
  description       = "ECR, DynamoDB, package installs"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}
