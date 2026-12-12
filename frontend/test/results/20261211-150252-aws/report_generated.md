# System test report: aws

- Directory: `https://mhniymepak.execute-api.us-east-1.amazonaws.com`
- Quiz: `cs6650-week1` · git `4abbaa8`
- Run: 2026-12-11T15:03:04 → 2026-12-11T15:36:02
- Clock: this machine's clock ran at 0.931× real time (wall clock -2118 ms off); every timing below is corrected against NTP (pool.ntp.org). End-of-run check: 0.936× (the rate changed by 0.5%, so long timings may be off by up to that much)

![summary](charts/00_summary.png)

| ID | Feature | Pass condition | Result | Key numbers | Charts |
|---|---|---|---|---|---|
| F2-B | Create game | 201 with a 6-digit PIN, wsUrl, hostToken, claimBy and status CREATED | ✅ passed | median 87.5 ms, p95 159.1 ms | [1](charts/F2B_create_latency.png) |
| F3 | Lookup | GET /games/{pin} returns the right status and joinable for CREATED, LOBBY and PLAYING | ✅ passed | median lookup 64.6 ms | [1](charts/F3_lookup_latency.png) |
| F4 | Host claim and lobby | claimed arrives, then lobby about once per second with correct playerCount and connectedCount | ✅ passed | median lobby interval 1.0 s; changes shown within 822 ms | [1](charts/F4_lobby.png) |
| F5 | Join | joined returns a token; the lobby count goes up | ✅ passed | median join 91.5 ms | [1](charts/F5_join.png) |
| F6-B | Start | Every player gets question (with sentAt); the host gets host_question | ✅ passed | 10 players, spread 3.8 ms, median start→question 32.9 ms; server clock 40.9 ms off real time | [1](charts/F6B_broadcast.png) |
| F7 | Answer | answer_ack echoes reqId; host progress.answered goes up | ✅ passed | median ack 31.0 ms | [1](charts/F7_answers.png) |
| F8 | Question close and scoring | Points = round(1000 x (1 - responseMs / (2 x timeLimitMs))), clamped to 0..1,000, or 0 if wrong; tied scores share a rank (1, 2, 2, 4); top5 correct; host_results has the right distribution and answered; both closedBy values (TIMER, ALL_ANSWERED) occur | ✅ passed | 12 point checks, 0 mismatches; closedBy ['ALL_ANSWERED', 'TIMER'] | [1](charts/F8_scoring.png) |
| F9 | Next and final | next opens the next question; after the last one, everyone gets final with reason COMPLETED and sockets close with 1000 | ✅ passed | median next→question 25.1 ms | [1](charts/F9_next.png) |
| F10-B | Persistence | GET /games/{pin}/results matches final; lookup returns 410 with status ENDED | ✅ passed | results readable 80.1 ms after final | [1](charts/F10B_persistence.png) |
| F11 | Rejoin | A player who reconnects with the token gets a correct snapshot | ✅ passed | median rejoin 91.6 ms | [1](charts/F11_rejoin.png) |
| F12 | Host end | end sends final with reason HOST_ENDED; results are saved | ✅ passed | results saved 134.1 ms after end | [1](charts/F12_persistence.png) |
| F13-B | Health endpoint | /healthz reports correct capacity, reserved, connections and activeGames | ✅ passed | capacity 32000 (expected 32000) | [1](charts/F13B_health.png) |
| F15 | Client interop | The frontend terminal client (1 host, 5 bots) plays a full game against the real stack; the host gets final with reason COMPLETED, every player finishes without an error, and the player count matches | ✅ passed | full game in 45.1 s | [1](charts/F15_interop.png) |
| S9 | Simple scaling test | Games force the fleet to scale out with an acceptable delay for every host; once the games finish, the fleet scales back in | ✅ passed | burst: peak 4 servers, max host delay 218 s; gradual: peak 4 servers, max host delay 217 s; max: peak 3 servers, max host delay 87 s | [1](charts/S9_burst_timeline.png) [2](charts/S9_burst_host_delay.png) [3](charts/S9_burst_cloudwatch.png) [4](charts/S9_gradual_timeline.png) [5](charts/S9_gradual_host_delay.png) [6](charts/S9_gradual_cloudwatch.png) [7](charts/S9_max_timeline.png) [8](charts/S9_max_host_delay.png) [9](charts/S9_max_cloudwatch.png) |

## S9 scaling scenarios

| Scenario | Capacity/server | Games | Servers (start → peak) | New server ready after | Max host delay | Hosts that waited | Scale-in |
|---|---|---|---|---|---|---|---|
| burst | 32000 | 3 | 1 → 4 | 99 s, 110 s, 89 s | 217.9 s | 2 | 4.6 min |
| gradual | 32000 | 9 | 1 → 4 | 161 s, 105 s, 110 s | 216.7 s | 5 | 5.2 min |
| max | 32000 | 2 | 1 → 3 | 100 s, 105 s | 87.3 s | 1 | 4.1 min |

Fleet Manager settings: `BOOT_TIMEOUT_SEC=600`, `CLAIM_TIMEOUT_SEC=600`, `EMPTY_BEFORE_DRAIN_SEC=120`, `HEARTBEAT_DEAD_SEC=30`, `MAX_SERVERS=0`, `SCALE_IN_PER_RUN=1`, `SPARE_SERVERS=1`, `TERMINAL_TTL_SEC=604800`

![S9_burst_timeline.png](charts/S9_burst_timeline.png)

![S9_burst_host_delay.png](charts/S9_burst_host_delay.png)

![S9_burst_cloudwatch.png](charts/S9_burst_cloudwatch.png)

![S9_gradual_timeline.png](charts/S9_gradual_timeline.png)

![S9_gradual_host_delay.png](charts/S9_gradual_host_delay.png)

![S9_gradual_cloudwatch.png](charts/S9_gradual_cloudwatch.png)

![S9_max_timeline.png](charts/S9_max_timeline.png)

![S9_max_host_delay.png](charts/S9_max_host_delay.png)

![S9_max_cloudwatch.png](charts/S9_max_cloudwatch.png)


## All charts

![F2B_create_latency.png](charts/F2B_create_latency.png)

![F3_lookup_latency.png](charts/F3_lookup_latency.png)

![F4_lobby.png](charts/F4_lobby.png)

![F5_join.png](charts/F5_join.png)

![F6B_broadcast.png](charts/F6B_broadcast.png)

![F7_answers.png](charts/F7_answers.png)

![F8_scoring.png](charts/F8_scoring.png)

![F9_next.png](charts/F9_next.png)

![F10B_persistence.png](charts/F10B_persistence.png)

![F11_rejoin.png](charts/F11_rejoin.png)

![F12_persistence.png](charts/F12_persistence.png)

![F13B_health.png](charts/F13B_health.png)

![F15_interop.png](charts/F15_interop.png)

