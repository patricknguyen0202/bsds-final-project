# System test report: aws

- Directory: `https://6281t3t6t4.execute-api.us-east-1.amazonaws.com`
- Quiz: `cs6650-week1` · git `4abbaa8`
- Run: 2026-12-11T12:35:38 → 2026-12-11T13:21:42

![summary](charts/00_summary.png)

| ID | Feature | Pass condition | Result | Key numbers | Charts |
|---|---|---|---|---|---|
| F2-B | Create game | 201 with a 6-digit PIN, wsUrl, hostToken, claimBy and status CREATED | ✅ passed | median 90.8 ms, p95 177.0 ms | [1](charts/F2B_create_latency.png) |
| F3 | Lookup | GET /games/{pin} returns the right status and joinable for CREATED, LOBBY and PLAYING | ✅ passed | median lookup 56.7 ms | [1](charts/F3_lookup_latency.png) |
| F4 | Host claim and lobby | claimed arrives, then lobby about once per second with correct playerCount and connectedCount | ✅ passed | median lobby interval 0.9 s; changes shown within 846 ms | [1](charts/F4_lobby.png) |
| F5 | Join | joined returns a token; the lobby count goes up | ✅ passed | median join 84.0 ms | [1](charts/F5_join.png) |
| F6-B | Start | Every player gets question (with sentAt); the host gets host_question | ✅ passed | 10 players, spread 2.6 ms, median start→question 26.7 ms; server clock n/a ms off real time | [1](charts/F6B_broadcast.png) |
| F7 | Answer | answer_ack echoes reqId; host progress.answered goes up | ✅ passed | median ack 29.1 ms | [1](charts/F7_answers.png) |
| F8 | Question close and scoring | Points = round(1000 x (1 - responseMs / (2 x timeLimitMs))), clamped to 0..1,000, or 0 if wrong; tied scores share a rank (1, 2, 2, 4); top5 correct; host_results has the right distribution and answered; both closedBy values (TIMER, ALL_ANSWERED) occur | ❌ failed | 0 point checks, 0 mismatches; closedBy [] |  |
| F9 | Next and final | next opens the next question; after the last one, everyone gets final with reason COMPLETED and sockets close with 1000 | ✅ passed | median next→question 27.6 ms | [1](charts/F9_next.png) |
| F10-B | Persistence | GET /games/{pin}/results matches final; lookup returns 410 with status ENDED | ✅ passed | results readable 77.2 ms after final | [1](charts/F10B_persistence.png) |
| F11 | Rejoin | A player who reconnects with the token gets a correct snapshot | ✅ passed | median rejoin 89.6 ms | [1](charts/F11_rejoin.png) |
| F12 | Host end | end sends final with reason HOST_ENDED; results are saved | ✅ passed | results saved 126.5 ms after end | [1](charts/F12_persistence.png) |
| F13-B | Health endpoint | /healthz reports correct capacity, reserved, connections and activeGames | ✅ passed | capacity 32000 (expected 32000) | [1](charts/F13B_health.png) |
| F15 | Client interop | The frontend terminal client (1 host, 5 bots) plays a full game against the real stack; the host gets final with reason COMPLETED, every player finishes without an error, and the player count matches | ❌ failed | full game in 47.6 s |  |
| S9 | Simple scaling test | Games force the fleet to scale out with an acceptable delay for every host; once the games finish, the fleet scales back in | ✅ passed | burst: peak 4 servers, max host delay 101 s; gradual: peak 4 servers, max host delay 20 s; max: peak 3 servers, max host delay 1 s | [1](charts/S9_burst_timeline.png) [2](charts/S9_burst_host_delay.png) [3](charts/S9_burst_cloudwatch.png) [4](charts/S9_gradual_timeline.png) [5](charts/S9_gradual_host_delay.png) [6](charts/S9_gradual_cloudwatch.png) [7](charts/S9_max_timeline.png) [8](charts/S9_max_host_delay.png) [9](charts/S9_max_cloudwatch.png) |

## Failures

### F8 Question close and scoring

```
s)
>                   assert [dict(e) for e in r["top5"]] == board[:5], f"Q{q + 1}: top5 {r['top5']}"
E                   AssertionError: Q1: top5 [{'rank': 1, 'username': 'p1_fast', 'score': 985}, {'rank': 2, 'username': 'p2_tie', 'score': 963}, {'rank': 2, 'username': 'p3_tie', 'score': 963}, {'rank': 4, 'username': 'p4_slow', 'score': 0}]
E                   assert [{'rank': 1, ..., 'score': 0}] == [{'rank': 1, ..., 'score': 0}]
E                     
E                     At index 1 diff: [0m{[33m'[39;49;00m[33mrank[39;49;00m[33m'[39;49;00m: [94m2[39;49;00m, [33m'[39;49;00m[33musername[39;49;00m[33m'[39;49;00m: [33m'[39;49;00m[33mp2_tie[39;49;00m[33m'[39;49;00m, [33m'[39;49;00m[33mscore[39;49;00m[33m'[39;49;00m: [94m963[39;49;00m}[90m[39;49;00m != [0m{[33m'[39;49;00m[33mrank[39;49;00m[33m'[39;49;00m: [94m2[39;49;00m, [33m'[39;49;00m[33musername[39;49;00m[33m'[39;49;00m: [33m'[39;49;00m[33mp2_tie[39;49;00m[33m'[39;49;00m, [33m'[39;49;00m[33mscore[39;49;00m[33m'[39;49;00m: [94m962...
E                     
E                     ...Full output truncated, use '-vv' to show

test/system/test_gameplay.py:252: AssertionError
```

### F15 Client interop

```
ttps://6281t3t6t4.execute-api.us-east-1.amazonaws.com', quiz_id='cs6650-week1', expected_capacity=None, directory=<harness.Directory object at 0x77e309433bd0>), rec = <recording.BoundRecorder object at 0x77e30948a190>

    @pytest.mark.feature("F15", "Client interop")
    def test_F15_client_interop(stack, rec):
        backend = BackendRouter(stack.locality, base_url=stack.base_url)
        events = []
    
        def on_event(who, message):
            events.append({"t": time.monotonic(), "who": who, "type": message["type"]})
    
        started = time.monotonic()
        outcome = asyncio.run(run_simulation(backend, stack.quiz_id, BOTS, max_players=20,
                                             lobby_wait_sec=1.0, results_pause_sec=0.5, on_event=on_event))
        duration = time.monotonic() - started
        rec.metric("game_duration_sec", duration, "s", players=BOTS)
    
        host = outcome["host"]
        assert not isinstance(host, BaseException), f"host failed: {host!r}"
        assert host["reason"] == "COMPLETED", f"host final reason {host['reason']}"
>       assert host["player_count"] == BOTS
E       assert 4 == 5

test/system/test_interop.py:31: AssertionError
```


## S9 scaling scenarios

| Scenario | Capacity/server | Games | Servers (start → peak) | New server ready after | Max host delay | Hosts that waited | Scale-in |
|---|---|---|---|---|---|---|---|
| burst | 32000 | 3 | 2 → 4 | 82 s, 127 s | 101.3 s | 1 | 12.5 min |
| gradual | 32000 | 9 | 2 → 4 | 82 s, 143 s | 20.5 s | 1 | 12.2 min |
| max | 32000 | 2 | 2 → 3 | 104 s | 1.2 s | 0 | 11.5 min |

Fleet Manager settings: `BOOT_TIMEOUT_SEC=600`, `CLAIM_TIMEOUT_SEC=600`, `EMPTY_BEFORE_DRAIN_SEC=600`, `HEARTBEAT_DEAD_SEC=30`, `MAX_SERVERS=0`, `SCALE_IN_PER_RUN=1`, `SPARE_SERVERS=1`, `TERMINAL_TTL_SEC=604800`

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

![F9_next.png](charts/F9_next.png)

![F10B_persistence.png](charts/F10B_persistence.png)

![F11_rejoin.png](charts/F11_rejoin.png)

![F12_persistence.png](charts/F12_persistence.png)

![F13B_health.png](charts/F13B_health.png)

