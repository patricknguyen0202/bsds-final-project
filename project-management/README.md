# Project management

How the team moved from the initial design to the final system: how the work was split, how we kept each other unblocked, and what went wrong along the way.

## How we worked

- **A plan with an order and due dates.** The project proposal broke the system into tasks with desired dates and an owner for each, and we followed that sequence. Work that others depended on (specs, the DynamoDB tables, the connection layer) came first, and work that needed them (gameplay, the Directory, system tests) came after.
- **Regular meetings.** We met weekly so everyone knew where each task stood, and we re-planned together when something slipped.
- **Teams for day-to-day updates.** We posted progress on Teams as it happened. When a piece landed that someone else was waiting for, we said so, so that person knew they were unblocked and could start.
- **A GitHub project board.** Every task was an issue on one board with a status (Todo, In Progress, Done, Long Term) and an owner. `Project Management Board Tasks - Sheet1.csv` in this folder is an export of that board.
- **Written contracts between parts.** Each part had a written spec that teammates built or aligned their code to (the Fleet Manager, for example, was checked against its spec after it landed): `api.yaml`, `specs/directory-api.yaml`, `specs/fleet-manager.yaml`, `specs/gameplay-websocket.yaml` (the three specs were written by Jared), and `docs/data-storage-spec.md` (Camille). Teammates worked in parallel against these, and every change went to `main` through a pull request that CI checked (Go tests, the Docker build and Terraform validation).

## Who did what

| Owner | Area | Main pieces |
|---|---|---|
| Jared | Architecture, specs and the frontend | System architecture documents, the Directory, Fleet Manager and gameplay specs, the host and player terminal clients, a fake backend for testing without servers |
| Quang | Product owner, Directory and system testing | Sprint planning and backlog, the Directory API and API Gateway, test plans, the Locust stress tests and their analysis |
| Camille | Data storage, game server gameplay and DevOps | DynamoDB design and Terraform, the game server's registration, heartbeat and gameplay, the Dockerfile, ECR push script and CI, a local stack script |
| Hao | Connection layer, networking and the Fleet Manager | The WebSocket connection layer, VPC and Auto Scaling Terraform, the Fleet Manager, connection capacity and error-handling tests |

## Board snapshot

36 items on the board: **31 Done, 2 In Progress, 1 Todo, 2 Long Term**.

| Owner | Items | Done | Still open |
|---|---|---|---|
| Jared | 8 | 8 | none |
| Quang | 9 | 8 | sprint planning and backlog (ongoing by nature) |
| Camille | 7 | 7 | none |
| Hao | 7 | 7 | none |
| Unassigned | 5 | 1 (end-to-end integration) | final report and presentation (in progress), Grafana and Prometheus setup (not done), two long-term items |

The Grafana and Prometheus setup was not done: we used CloudWatch metrics and the Locust reports for observability instead. A proper user interface and a real-time leaderboard are long-term items, outside the scope of this project.

## From design to the final system

Pull requests merged to `main`, in order:

| Date | What landed |
|---|---|
| Oct 27 to Nov 28 | Initial repository, `api.yaml` (Nov 14)(Jared), the storage spec (Nov 23)(Camille), the frontend suite with its fake backend (Nov 28) (Jared)|
| Dec 1 | Game server connection layer (Hao) and the Terraform for the network and Auto Scaling group (Hao) |
| Dec 4 | The Directory, Fleet Manager and gameplay specs in `specs/` (Jared) |
| Dec 2 to 3 | DynamoDB tables and the quiz seed (Camille); server registration and heartbeat (Camille) |
| Dec 6 | Fleet Manager (Hao) |
| Dec 7 | Directory API and API Gateway (Quang); gameplay on the game server (Camille) |
| Dec 8 | Local stack script and a stability fix for a flaky connection test (Camille, Hao) |
| Dec 12 | System tests and Locust stress tests (Quang); error-handling tests (Hao) |

The order followed the dependencies: specs, then storage and connection layer, then the pieces that need them (Fleet Manager, Directory, gameplay), then end-to-end and stress testing.

## Problems we hit, and what we did

| Problem | What we did |
|---|---|
| **The architecture document, `api.yaml` and the implementation disagreed** in places (for example, the document's capacity check cannot be written as a DynamoDB condition, and tied players would overwrite each other in the Results table). | Wrote the differences down in `docs/data-storage-spec.md` ("Differences from the architecture document") and agreed the changes with the teammate they affected, including switching the start and end writes to transactions with Hao. |
| **Work slipped past the plan.** Several items landed after their plan dates: the Fleet Manager by about two days, the Directory and gameplay by about a week, and the stress tests by about two weeks. | Re-planned in early December: each person got a shared target date, and the remaining items were ordered by what unblocked others. |
| **People were blocked by each other.** The system tests needed the real gameplay and a locally runnable Directory. | Camille built the local Directory runner and a one-command local stack so testing could proceed without AWS, and the team posted on Teams when these were ready. |
| **Open design questions.** Players joining a 30,000-player game would hit the API throttle (429). Whether to remove the WebSocket rate-limit errors from the API. | Decided as a team: keep the 2,000 requests per second throttle, have the player client retry with backoff, and measure it. Kept the Directory's 429 responses. Recorded in `docs/known-issues.md`. |
| **A flaky test** (`TestSlowClientDoesNotBlockOthers`) failed in some runs under the race detector. | Quang reported it, and Hao fixed it in a separate pull request. |
| **Cloud limits.** The Learner Lab caps vCPUs per region, the load generators became the bottleneck before the server did, and the AWS account was deactivated before the placement test could run on AWS. | Documented these as limits in the stress-test report, ran the placement comparison locally with the same code and data, and treated the unmeasured parts as open. |

## Where to find things

| What | Where |
|---|---|
| Task board export | `project-management/Project Management Board Tasks - Sheet1.csv` |
| Specs | `api.yaml`, `specs/` |
| Storage design and conditional writes | `docs/data-storage-spec.md` |
| Known issues and decisions | `docs/known-issues.md` |
| Server code, tests and local stack | `server/` (`server/scripts/local_stack.sh`) |
| Infrastructure | `infra/` |
| Frontend | `frontend/` |
| System and stress tests | `system-tests/` |
