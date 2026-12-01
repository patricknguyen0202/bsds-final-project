# Optional load generator instances for capacity and stress tests. Off by
# default (loadgen_count = 0). They sit in the same VPC so results measure the
# server, not the internet between a laptop and AWS.
#
# Each one has the game server image pulled and ready; run the load tool with
#   docker run --rm --network host --ulimit nofile=1048576:1048576 \
#     --entrypoint /conntest <image> -url ws://<server-private-ip>:8080/ws ...

variable "loadgen_count" {
  type    = number
  default = 0
}

variable "loadgen_instance_type" {
  type    = string
  default = "t3.large"
}

resource "aws_security_group" "loadgen" {
  count = var.loadgen_count > 0 ? 1 : 0

  name        = "${var.name}-loadgen"
  description = "Load generators: outbound only"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-loadgen" }
}

resource "aws_vpc_security_group_egress_rule" "loadgen_all" {
  count = var.loadgen_count > 0 ? 1 : 0

  security_group_id = aws_security_group.loadgen[0].id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_instance" "loadgen" {
  count = var.loadgen_count

  ami                    = data.aws_ssm_parameter.al2023.value
  instance_type          = var.loadgen_instance_type
  subnet_id              = aws_subnet.public[count.index % var.az_count].id
  vpc_security_group_ids = [aws_security_group.loadgen[0].id]
  iam_instance_profile   = data.aws_iam_instance_profile.lab.name

  metadata_options {
    http_tokens = "required"
  }

  user_data = <<-EOF
    #!/bin/bash
    set -x
    # A client opening 30k+ sockets to one server ip:port needs that many
    # local ports: the default range (32768-60999) gives only ~28k.
    cat > /etc/sysctl.d/90-loadgen.conf <<'CONF'
    net.ipv4.ip_local_port_range = 1024 65535
    fs.file-max = 2097152
    fs.nr_open = 2097152
    net.netfilter.nf_conntrack_max = 262144
    CONF
    modprobe nf_conntrack || true
    sysctl --system || true
    dnf install -y docker
    systemctl enable --now docker
    until aws ecr get-login-password --region ${var.aws_region} \
            | docker login --username AWS --password-stdin ${local.registry} \
          && docker pull ${var.image}; do
      sleep 10
    done
    touch /var/run/loadgen-ready
  EOF

  tags = { Name = "${var.name}-loadgen-${count.index}", Role = "loadgen" }
}

output "loadgen_instance_ids" {
  value = aws_instance.loadgen[*].id
}
