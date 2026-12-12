# System test report: localhost

- Directory: `http://localhost:3000`
- Quiz: `cs6650-week1` · git `4abbaa8`
- Run: 2026-12-11T14:44:21 → 2026-12-11T14:45:08
- Clock: this machine's clock ran at 0.939× real time (wall clock -144 ms off); every timing below is corrected against NTP (pool.ntp.org). End-of-run check: 0.935×

![summary](charts/00_summary.png)

| ID | Feature | Pass condition | Result | Key numbers | Charts |
|---|---|---|---|---|---|
| F2-B | Create game | 201 with a 6-digit PIN, wsUrl, hostToken, claimBy and status CREATED | ✅ passed | median 33.3 ms, p95 38.2 ms | [1](charts/F2B_create_latency.png) |
| F3 | Lookup | GET /games/{pin} returns the right status and joinable for CREATED, LOBBY and PLAYING | ✅ passed | median lookup 14.6 ms | [1](charts/F3_lookup_latency.png) |
| F4 | Host claim and lobby | claimed arrives, then lobby about once per second with correct playerCount and connectedCount | ✅ passed | median lobby interval 1.1 s; changes shown within 845 ms | [1](charts/F4_lobby.png) |
| F5 | Join | joined returns a token; the lobby count goes up | ✅ passed | median join 7.1 ms | [1](charts/F5_join.png) |
| F6-B | Start | Every player gets question (with sentAt); the host gets host_question | ✅ passed | 10 players, spread 0.7 ms, median start→question 2.6 ms; server clock -1202.8 ms off real time | [1](charts/F6B_broadcast.png) |
| F7 | Answer | answer_ack echoes reqId; host progress.answered goes up | ✅ passed | median ack 1.8 ms | [1](charts/F7_answers.png) |
| F8 | Question close and scoring | Points = round(1000 x (1 - responseMs / (2 x timeLimitMs))), clamped to 0..1,000, or 0 if wrong; tied scores share a rank (1, 2, 2, 4); top5 correct; host_results has the right distribution and answered; both closedBy values (TIMER, ALL_ANSWERED) occur | ✅ passed | 12 point checks, 0 mismatches; closedBy ['ALL_ANSWERED', 'TIMER'] | [1](charts/F8_scoring.png) |
| F9 | Next and final | next opens the next question; after the last one, everyone gets final with reason COMPLETED and sockets close with 1000 | ✅ passed | median next→question 1.8 ms | [1](charts/F9_next.png) |
| F10-B | Persistence | GET /games/{pin}/results matches final; lookup returns 410 with status ENDED | ✅ passed | results readable 35.9 ms after final | [1](charts/F10B_persistence.png) |
| F11 | Rejoin | A player who reconnects with the token gets a correct snapshot | ✅ passed | median rejoin 7.2 ms | [1](charts/F11_rejoin.png) |
| F12 | Host end | end sends final with reason HOST_ENDED; results are saved | ✅ passed | results saved 574.4 ms after end | [1](charts/F12_persistence.png) |
| F13-B | Health endpoint | /healthz reports correct capacity, reserved, connections and activeGames | ✅ passed | capacity 32000 (expected 32000) | [1](charts/F13B_health.png) |
| F15 | Client interop | The frontend terminal client (1 host, 5 bots) plays a full game against the real stack; the host gets final with reason COMPLETED, every player finishes without an error, and the player count matches | ✅ passed | full game in 13.9 s | [1](charts/F15_interop.png) |
| S9 | Simple scaling test | Games force the fleet to scale out with an acceptable delay for every host; once the games finish, the fleet scales back in | ➖ skipped | not run |  |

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

