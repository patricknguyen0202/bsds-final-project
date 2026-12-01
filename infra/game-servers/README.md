# infra/game-servers

Terraform for the data plane: a VPC with public subnets in 2-3 AZs, the game server security
group, a launch template and the Auto Scaling group. DynamoDB, the Directory API and the Fleet
Manager live in their own modules.

```
network.tf    VPC, internet gateway, one public subnet per AZ, route table
security.tf   port 8080 from clients (/ws, /healthz); optional SSH; all egress
compute.tf    launch template (AL2023, LabInstanceProfile, IMDSv2) + ASG
user_data.sh.tftpl  kernel limits for 30k sockets, Docker, pull from ECR, run the server
outputs.tf    asg_name (for the Fleet Manager), vpc / subnet / security group IDs
loadgen.tf    optional load generator instances for capacity tests (off by default)
```

**Tested on Learner Lab (2026-12-01):** `apply` creates all resources; an instance launched from the
template boots, pulls the image from ECR with `LabInstanceProfile` and runs the server; the
capacity test (`docs/results/connection-capacity.md`) ran on it and held 50,000 sockets.
Not tested yet: the Fleet Manager driving the ASG (it does not exist yet).

## Deploy (Learner Lab)

1. Start the lab and copy the AWS credentials into `~/.aws/credentials`.
2. Push a game server image to ECR: `server/scripts/push_image.sh <tag>` (from the connection-layer
   PR) prints the URI for `image`. Instances keep retrying the pull, so the image can also be pushed
   right after `apply`.
3. Then:

```bash
cd infra/game-servers
cp terraform.tfvars.example terraform.tfvars   # set image
terraform init
terraform apply
terraform destroy   # at the end of every session
```

## Design notes

- **Direct to EC2, no load balancer.** Clients get `ws://<public-ip>:8080/ws` from the Directory, so
  instances need public IPs, and the subnets are public. There is no NAT gateway; instances reach
  ECR and DynamoDB through the internet gateway.
- **The Fleet Manager owns scaling.** No scaling policies. Scale-in protection is on for every
  instance, so lowering desired capacity never kills a server with a live game; the Fleet Manager
  terminates a DRAINING server explicitly with `TerminateInstanceInAutoScalingGroup`, which works
  on protected instances. Terraform ignores `desired_capacity` after the first apply so it does not
  undo the Fleet Manager.
- **Health check is EC2 status checks** (architecture doc). A server whose process died but whose
  instance is fine is caught by the Fleet Manager through missing heartbeats.
- **30,000 sockets per server** (`user_data.sh.tftpl`):
  - one fd per socket: `fs.file-max`, `fs.nr_open`, and `--ulimit nofile=1048576` on the container;
  - join storms: `net.core.somaxconn` and `tcp_max_syn_backlog` at 65535 (Go uses somaxconn as its
    listen backlog);
  - `nf_conntrack_max` at 262144, since Docker's netfilter tracks every connection;
  - `--network host`, so there is no Docker NAT or docker-proxy in front of every socket.
- **Changing the launch template** only affects new instances. Existing ones keep the old
  template until the Fleet Manager or the ASG replaces them.

## Variables

| Name | Default | Notes |
|---|---|---|
| `image` | (required) | ECR image URI with tag |
| `instance_type` | `t3.large` | `t3.small` for cheap functional runs |
| `capacity` / `max_conns` | 32000 / 33000 | `CAPACITY` / `MAX_CONNS` in the container |
| `az_count` | 2 | 2 or 3 |
| `asg_min` / `asg_max` / `asg_desired` | 1 / 6 / 1 | desired is only the starting size |
| `server_env` | `{}` | extra container env, e.g. table names |
| `client_cidrs` / `ssh_cidrs` | anywhere / none | |
| `aws_region` | `us-east-1` | |
| `loadgen_count` / `loadgen_instance_type` | 0 / `t3.large` | load generators in the same VPC |
