<!-- hand-edited report: report.py writes its plain version to report_generated.md instead -->
# System test results: AWS deployment

**Result: all 16 tests passed** (13 feature tests and 3 scaling scenarios) in 31 minutes.

| | |
|---|---|
| Run | 2026-12-11, 15:03 → 15:36 |
| Directory API | `https://mhniymepak.execute-api.us-east-1.amazonaws.com` |
| Code | git `4abbaa8`, plus the uncommitted test-suite changes |
| Quiz | `cs6650-week1`: 3 questions, 20 s each |
| Game servers | t3.large, capacity 32,000 player slots each, Auto Scaling group min 1 / max 6 |
| Fleet Manager | 1 spare server (`SPARE_SERVERS=1`); an empty server is removed after 120 s (`EMPTY_BEFORE_DRAIN_SEC=120`), at most 1 per minute |
| Test client | A laptop (WSL2) talking to us-east-1. One network round trip is about 25–35 ms. |

![summary](charts/00_summary.png)

*The summary chart shows each test's duration; green means passed. Most of the time goes to waiting: F8 runs a 20 s timer, F15 plays a full game with 20 s questions, and each S9 scenario waits for servers to boot and drain.*

## How to read the numbers

- **Timings are corrected for the test machine's clock.** This laptop's clock ran at 0.931× real time: it lost about 7 seconds every 100 seconds, which is a known WSL2 problem. At the start of the run the suite measured the clock against an internet time server (NTP), and every timing below is converted to real time. You can see the correction working: the server's 1-second lobby ticker measures exactly 1.00 s (F4), and the server's clock comes out only 41 ms away from real time (F6-B). Durations are accurate to about 0.5%, because the clock's drift rate itself moved slightly during the run (0.931× at the start, 0.936× at the end).
- **"Round trip" (RTT)** means one message to AWS and its reply. From this laptop that is about 28 ms, so any step that needs one message and one reply will take about 28 ms.
- **The chart links** in each section open the PNGs in `charts/`.

## Results at a glance

| ID | Feature | Pass condition | Result | Headline numbers |
|---|---|---|---|---|
| F2-B | Create game | 201 with a 6-digit PIN, wsUrl, hostToken, claimBy and status CREATED | ✅ | median 87 ms; all 4 error cases correct |
| F3 | Lookup | Right status and joinable for CREATED, LOBBY, PLAYING | ✅ | 52–67 ms; new status visible on the first read |
| F4 | Host claim and lobby | claimed, then lobby about once per second with correct counts | ✅ | lobby every 1.00 s; counts right after every change |
| F5 | Join | joined returns a token; lobby count goes up | ✅ | join 80–106 ms |
| F6-B | Start | Every player gets question (with sentAt); host gets host_question | ✅ | 10 players within 3.8 ms of each other |
| F7 | Answer | answer_ack echoes reqId; progress.answered goes up | ✅ | ack 26–31 ms; progress 1→5 |
| F8 | Question close and scoring | Formula, ties, top5, host_results, both closedBy values | ✅ | 12 of 12 scores exact; TIMER and ALL_ANSWERED both seen |
| F9 | Next and final | next opens the next question; final COMPLETED; close 1000 | ✅ | next → question 23–31 ms |
| F10-B | Persistence | Saved results match final; lookup 410 ENDED | ✅ | results readable 80 ms after the game ended |
| F11 | Rejoin | Reconnecting player gets a correct snapshot | ✅ | rejoin 82–99 ms in 3 situations |
| F12 | Host end | final HOST_ENDED; results saved | ✅ | results saved 134 ms after end |
| F13-B | Health endpoint | Correct capacity, reserved, connections, activeGames | ✅ | every step matched exactly |
| F15 | Client interop | Frontend client, 1 host + 5 bots, full game | ✅ | 45 s game, 5 of 5 players finished |
| S9 | Scaling | Fleet scales out with acceptable host delay, then back in | ✅ | 1 → 4 servers and back; worst host wait 218 s (see findings) |

---

# Feature tests

## F2-B Create game

**What it tests.** `POST /games` places a new game on a game server and returns everything the host needs. The test creates 10 games and checks every response. It then sends four bad requests that the Directory must reject.

**Results** ([chart](charts/F2B_create_latency.png))

- All 10 creates returned **201** with a 6-digit PIN, a `ws://…/ws` address, a host token, status `CREATED` and a `Location: /games/{pin}` header. All 10 PINs were different.
- **Latency:** 159 ms for the first request, then 80–98 ms (median 87 ms).
- **`claimBy`** was 599.1–600.0 s after the request was sent. The spec says 600 s.
- **Error cases:** `maxPlayers` 0 → 400, `maxPlayers` 30,001 → 400, missing `quizId` → 400, unknown quiz → 404.

![F2-B](charts/F2B_create_latency.png)

**What it means.** Creating a game takes about 3 round trips' worth of time. Inside the Directory Lambda that covers reading the quiz, scanning the Servers table and one DynamoDB transaction that reserves the slots and creates the game. The first request is slower because it opens a new HTTPS connection and may start a fresh Lambda instance (a "cold start").

`claimBy` lands up to a second short of 600 s because the server stores `createdAt` in whole seconds. That fraction of a second is dropped.

The test takes 25 s in total because afterwards it claims and ends all 10 games, so no reserved slots are left behind.

## F3 Lookup

**What it tests.** `GET /games/{pin}` tells players where a game is and whether they can join. The test looks one game up in each of its states.

**Results** ([chart](charts/F3_lookup_latency.png))

| Game status | HTTP | `joinable` | Latency | New status visible after |
|---|---|---|---|---|
| CREATED (host not connected yet) | 200 | false | 52 ms | first read |
| LOBBY (host connected) | 200 | true | 62 ms | first read |
| PLAYING (game started) | 200 | false | 67 ms | first read |
| unknown PIN `000000` | 404 | | 67 ms | |
| malformed PIN `12ab56` | 400 | | | |

![F3](charts/F3_lookup_latency.png)

**What it means.** Each lookup is one round trip plus one DynamoDB read, about 55–65 ms. The status changes are made by the game server, yet they were visible on the very first lookup afterwards. That's because the Directory uses strongly consistent reads, so a player never sees a stale status. Only a game in LOBBY is joinable, which is what clients use to decide whether to join (CREATED: wait for the host; PLAYING: only rejoin).

## F4 Host claim and lobby

**What it tests.** When the host connects, the first message must be `claimed`. After that, the host gets a `lobby` message about every second with the player count (players who joined) and the connected count (players whose socket is open). The test joins three players about 1.3 s apart, then drops one, and watches the counts.

**Results** ([chart](charts/F4_lobby.png))

- `claimed` arrived 35 ms after `host_claim`, as the first message, with phase LOBBY and 0 players.
- **8 lobby messages, exactly 1.00 s apart.** The first arrived 1.01 s after the claim.

| Lobby message at | playerCount | connectedCount | What had happened |
|---|---|---|---|
| 1.01 s | 0 | 0 | |
| 2.01 s | 1 | 1 | lobby_a joined at 1.41 s |
| 3.00 s | 2 | 2 | lobby_b joined at 2.78 s |
| 3.99 s | 2 | 2 | |
| 4.99 s | 3 | 3 | lobby_c joined at 4.16 s |
| 5.98 s | 3 | **2** | lobby_c disconnected at 5.49 s |
| 6.97 s, 7.97 s | 3 | 2 | |

![F4](charts/F4_lobby.png)

**What it means.** The lobby is a 1-second ticker on the game server, and the corrected clock shows it ticking at exactly 1.00 s. Each change appeared in the next lobby message, 0.2–0.8 s later depending on where in the 1-second cycle it happened. When lobby_c dropped, the player count stayed at 3 and only the connected count fell to 2. That's intended: a dropped player keeps their place and can rejoin with their token (F11).

## F5 Join

**What it tests.** Five players join one at a time. Each must get `joined` with a token, and the host's lobby count must go up by one each time.

**Results** ([chart](charts/F5_join.png))

- `joined` arrived 80–106 ms after the player started connecting. Each player got a different token of at least 16 characters.
- The host's lobby count went 1, 2, 3, 4, 5, about 900 ms after each `joined`.

![F5](charts/F5_join.png)

**What it means.** A join is about three round trips: open the TCP connection, the WebSocket handshake, then `join` → `joined`. The roughly 900 ms until the host sees the new count isn't slowness. The lobby message only goes out once a second, and the test starts each join right after a lobby message arrives. So the next tick is about 1,000 ms − 90 ms later.

## F6-B Start

**What it tests.** When the host presses start, every player gets the `question` message (with the server's `sentAt` timestamp) and the host gets `host_question` with the question text and the four options. The test uses 10 players.

**Results** ([chart](charts/F6B_broadcast.png))

- The host got `host_question` 32.7 ms after sending start, with the text, 4 options and a 20,000 ms time limit.
- All 10 players got `question` 30–34 ms after start. **The first and last player were only 3.8 ms apart.**
- All 10 copies had the same `sentAt`, which shows it was one broadcast.
- **Server clock check:** comparing `sentAt` with real time puts the server's clock about 41 ms ahead of real time.

![F6-B](charts/F6B_broadcast.png)

**What it means.** Start → question is one round trip: the start goes up and the question comes down. The server builds the question message once and hands the same bytes to every player's socket (`ws.Prepare` + `ws.Broadcast`), so delivery is almost simultaneous. That matters for fairness, since every player's timer starts at nearly the same moment.

The 41 ms clock figure also validates the clock correction. AWS servers keep accurate time, and before correction this laptop's numbers put the server anywhere from −640 ms to +5 s off. The remaining 41 ms is within the calibration's precision.

## F7 Answer

**What it tests.** Five players answer one after another, 0.8 s apart. Each answer carries a request ID (`reqId`), and its `answer_ack` must echo it. The host's `progress.answered` count must go up with each answer.

**Results** ([chart](charts/F7_answers.png))

- `answer_ack` arrived 26–31 ms after each answer, with the matching `reqId` and question number.
- The host's progress went **1, 2, 3, 4, 5**, one message per answer, 0.89 s apart. The connected count stayed 5.
- The question closed with `closedBy: ALL_ANSWERED` as soon as the fifth answer arrived.

![F7](charts/F7_answers.png)

**What it means.** An answer is one round trip. The progress messages are 0.89 s apart because the test waits 0.8 s between answers, plus each answer's round trip. The server limits progress to one message every 500 ms, so with 0.8 s spacing every answer produced one. With many players answering at once, the host would get one progress update every half second instead of one per answer.

## F8 Question close and scoring

**What it tests.** That scoring follows the formula exactly, that tied scores share a rank, that the top 5 and `host_results` are right, and that a question can close both ways: when everyone has answered, or when the timer runs out.

The test first plays a short game with 4 players picking each of the 4 options, to learn the correct answers (1, 2, 0). It then plays a game where it controls who is right and how fast:

**Formula:** points = round(1000 × (1 − responseMs / (2 × 20,000))), or 0 if wrong. Halves round up, as the server's Go `math.Round` does.

| Question | p1_fast | p2_tie | p3_tie | p4_slow | Closed by |
|---|---|---|---|---|---|
| Q1 | right, 600 ms → **985** | right, 1,500 ms → **963** (962.5 rounds up) | right, 1,500 ms → **963** | wrong → **0** | everyone answered, 1.6 s |
| Q2 | right, 0 ms → **1000** | wrong → **0** | right, 2,500 ms → **938** | no answer → **0** | **timer, 20.95 s** |
| Q3 | wrong → **0** | right, 1,515 ms → **962** | right, 1,515 ms → **962** | right, 3,000 ms → **925** | everyone answered, 3.3 s |

| After | Scores (rank) |
|---|---|
| Q1 | p1 985 (1) · p2 963 (2) · p3 963 (2) · p4 0 (**4**) |
| Q2 | p1 1985 (1) · p3 1901 (2) · p2 963 (3) · p4 0 (4) |
| Q3 | p3 2863 (1) · p1 1985 (2) · p2 1925 (3) · p4 925 (4) |

**Results** ([chart](charts/F8_scoring.png))

- **All 12 scores matched the formula exactly**, including the 962.5 → 963 case that the earlier run got wrong.
- **Ties:** p2 and p3 tied on 963 after Q1 and both got rank 2, so the next player is rank 4. That's competition ranking (1, 2, 2, 4).
- **Top 5 and `host_results`:** the top 5, answer counts per option, the number answered and the correct option were right after every question.
- **Both close paths:** Q2 closed by `TIMER` at 20.95 s, which is the 20 s limit plus the 1 s grace period. Q1 and Q3 closed by `ALL_ANSWERED` right after the last answer (at 1.5 s and 3.0 s).

![F8](charts/F8_scoring.png)

**What it means.** On the left chart every point sits on the dashed line, so the server's points equal the formula everywhere. On the right chart, the timer question takes the full 21 s and the others close as soon as the last player answers, which is the early-finish rule. Answering faster is worth only a little: an instant correct answer gets 1000 and one at the very end of the 20 s gets 500, so being right matters far more than being fast.

## F9 Next and final

**What it tests.** After each question's results, the host's `next` opens the next question for everyone. After the last question, `next` ends the game: everyone gets `final` with reason COMPLETED, and the server closes every socket with code 1000 (normal close).

**Results** ([chart](charts/F9_next.png))

- `next` → `host_question` took 23–28 ms; `next` → each player's `question` took 23–28 ms.
- `next` after the last question → `final` took 25 ms.
- Host and all 3 players got `final` (COMPLETED, 3 players), and all 4 sockets closed with code **1000**.

![F9](charts/F9_next.png)

**What it means.** Moving to the next question is a single round trip, the same as start (F6-B). The close code 1000 tells clients the game ended normally, so they don't try to reconnect.

## F10-B Persistence

**What it tests.** When a game ends, the game server writes the leaderboard to DynamoDB. `GET /games/{pin}/results` must then return exactly what players saw in `final`, and looking the game up must return 410 (gone) with status ENDED.

The F9 game had one player always right (flow_a, 400 ms answers), one right only on Q1 (flow_b, 250 ms) and one never right (flow_c).

**Results** ([chart](charts/F10B_persistence.png))

| Player | Score in `final` | Score in GET /results | Why |
|---|---|---|---|
| flow_a | 2970 (rank 1) | 2970 (rank 1) | 3 × 990 (400 ms answers) |
| flow_b | 994 (rank 2) | 994 (rank 2) | 993.75 rounded |
| flow_c | 0 (rank 3) | 0 (rank 3) | never right |

- Results were readable **80 ms** after the game ended. The request itself took 61 ms.
- `GET /games/{pin}` returned **410** with status `ENDED`.

![F10-B](charts/F10B_persistence.png)

**What it means.** The game server saves results in the background after sending `final` (write W5 in the data spec): first the leaderboard rows, then the game's final status, which also releases its reserved slots. That finished within 80 ms. A finished game can't be joined again, and 410 tells the client exactly that.

## F11 Rejoin

**What it tests.** A player whose connection drops can reconnect with their token and get a `snapshot` with enough state to carry on.

**Results** ([chart](charts/F11_rejoin.png))

| Situation | Rejoin time | Snapshot |
|---|---|---|
| Dropped mid-question, before answering | 99 ms | phase QUESTION, question 0, `answeredCurrent` false, time left between 0 and 20 s, score 0, rank none yet. The player then answered successfully. |
| Mid-question, after answering (second socket opened) | 92 ms | `answeredCurrent` true. The old socket was closed with code **4009** (superseded). |
| During results | 82 ms | phase RESULTS; score and rank equal to that player's `results` message |
| Wrong token | | error `INVALID_TOKEN`, socket closed with code **4001** |

![F11](charts/F11_rejoin.png)

**What it means.** A rejoin costs about three round trips (TCP, WebSocket handshake, rejoin → snapshot), about 90 ms. A player who drops keeps their score and can still answer the open question. Code 4009 stops two sockets from playing as the same player, and the token check stops anyone from taking over another player's seat.

## F12 Host end

**What it tests.** The host can end a game early. Everyone gets `final` with reason HOST_ENDED and the results are still saved.

**Results** ([chart](charts/F12_persistence.png))

- The host ended after the first question. `final` (HOST_ENDED) arrived **28 ms** after `end`, for the host and both players, and all sockets closed with 1000.
- Results were saved **134 ms** after `end` and matched `final`: ender_2 999 (right, answered in about 40 ms), ender_1 0 (wrong).
- Lookup returned 410 ENDED.

![F12](charts/F12_persistence.png)

**What it means.** Ending early follows the same path as a normal finish: final leaderboard, normal close, results saved, slots released. Only the reason differs.

## F13-B Health endpoint

**What it tests.** `GET /healthz` on the game server must report its capacity and current load correctly as one game goes through its life (reserved slots, open sockets, active games).

**Results** ([chart](charts/F13B_health.png))

| Step | reserved | connections | activeGames | Why |
|---|---|---|---|---|
| start | 0 | 0 | 0 | idle server |
| host claims a 40-slot game | **40** | 1 | 1 | the game reserves its `maxPlayers` |
| 3 players join | 40 | **4** | 1 | host + 3 players |
| host starts | **3** | 4 | 1 | the reservation shrinks to the real player count |
| host ends | 0 | 0 | 0 | slots released, sockets closed |

Capacity was **32,000** at every step, the same value the server registered in the DynamoDB `Servers` table.

![F13-B](charts/F13B_health.png)

**What it means.** The `reserved` number is what the Directory uses to place games and what the Fleet Manager uses to scale. It shrinks at start because no one can join after that, so the unused slots go back to the pool for other games. S9 shows the same thing at scale (see "max": 30,000 reserved → 303).

## F15 Client interop

**What it tests.** The real frontend client code (`GameSessions` + `BackendRouter`, the same code `simulate.py` and the terminal app use) plays a full game against AWS: 1 host and 5 bots answering randomly.

**Results** ([chart](charts/F15_interop.png))

| Bot | Final score | Rank |
|---|---|---|
| bot_002 | 1382 | 1 |
| bot_004 | 845 | 2 |
| bot_005 | 797 | 3 |
| bot_001 | 0 | 4 |
| bot_003 | 0 | 4 |

- The game took **45 s**. The host got `final` COMPLETED with 5 players, and every bot finished without an error.

![F15](charts/F15_interop.png)

**What it means.** The client works end to end against the deployed system. The bots pick a random option after a random 20–80% of the time limit, so each 20 s question closes when the last bot answers (`ALL_ANSWERED`). That makes about 15 s per question, plus the lobby and the host's pauses: about 45 s. The two bots with 0 points share rank 4, as in F8.

This test failed in the earlier AWS run: the host started after a fixed 1 s even if a bot was still connecting. The client now waits until all expected players have joined (up to 30 s) before starting.

---

# S9 Scaling

## How scaling works (what to look for in the charts)

- **Servers fill by reserved slots, not by connected players.** A game reserves its `maxPlayers` slots when it is created. So these scenarios can fill 32,000-slot servers with only a few real bots.
- **Placement:** the Directory puts each game on the fullest server that still has room ("best fit"), so games pack onto as few servers as possible.
- **Spare server:** the Fleet Manager keeps 1 empty server ready (K = 1). When a game takes the last empty server, the Directory starts the Fleet Manager right away, which raises the Auto Scaling group's desired capacity. If no server has room, the host gets **503 NO_CAPACITY** and retries; this test retries every 10 s.
- **Scale-in:** a server that has been empty for 120 s is drained and terminated, at most one per minute, until only the spare is left.
- **Each scenario** starts from the resting fleet (1 server), creates its games, keeps them for 60 s, plays one question in each game, ends them, and waits until the fleet is back to 1 server.
- **Host delay:** the time from `POST /games` (including any 503 retries) until the game is claimed and ready for players.

| Scenario | Games | Servers | New server ready after (each scale-out) | Longest host wait | Hosts that waited | Back to 1 server after games ended |
|---|---|---|---|---|---|---|
| gradual | 9 × 8,000 slots, one every 15 s | 1 → 4 | 161 s, 105 s, 110 s | 217 s | 5 of 9 | 5.2 min |
| burst | 3 × 30,000 slots, all at once | 1 → 4 | 99 s, 110 s, 89 s | 218 s | 2 of 3 | 4.6 min |
| max | 2 × 30,000 slots (max game size), 300 real bots | 1 → 3 | 100 s, 105 s | 87 s | 1 of 2 | 4.1 min |

**Each chart set:**
- **Timeline:** top panel is servers (desired, in service, busy); bottom panel is reserved slots against the capacity of registered servers. ▲ marks when a game was created.
- **Host delay:** blue = placed at once; orange = got 503 and waited.
- **CloudWatch:** the Fleet Manager's own metrics, the Auto Scaling group's metrics and server CPU, at 1-minute resolution.

## S9 gradual: 9 quarter-server games, one every 15 s

![gradual timeline](charts/S9_gradual_timeline.png)
![gradual host delay](charts/S9_gradual_host_delay.png)
![gradual cloudwatch](charts/S9_gradual_cloudwatch.png)

**What happened:**
1. **0–45 s:** games 1–4 (8,000 slots each) were placed immediately (0.2–0.4 s) on the one server, filling it to exactly 32,000. That's best-fit packing. Game 1 used the last empty server, so the Fleet Manager raised desired capacity 1 → 2 at **t = 2 s**.
2. **60–120 s:** games 5–9 arrived while server 2 was still booting. Every one got 503 and kept retrying.
3. **t = 162 s:** server 2 registered (161 s after it was requested, the slowest boot of the run). **Games 6, 7, 8 and 9 got it**, and their four games filled it. Game 5, which had been waiting longest, missed out because its retry happened to come later.
4. Server 3 (requested at 168 s) was ready at 273 s, and game 5 was finally placed at 277 s, **217 s** after its first try. That used the spare again, so a 4th server was requested at 284 s and ready at 394 s, as the new spare.
5. **Peak, 4 servers:** two full, one with game 5 (8,000 slots), one empty spare. That's 3 busy + 1 spare, as designed.
6. **Scale-in:** the games ended at 347 s. Servers were terminated at 493, 552 and 612 s (120 s empty, then one per minute), and the fleet was back to 1 server at 658 s.

## S9 burst: three full-server games at the same moment

![burst timeline](charts/S9_burst_timeline.png)
![burst host delay](charts/S9_burst_host_delay.png)
![burst cloudwatch](charts/S9_burst_cloudwatch.png)

**What happened:**
1. **t = 0:** three hosts asked for 30,000-slot games at once. All three picked the one server, and DynamoDB's conditional write let exactly one succeed: burst-3 got it in **1.2 s**. The other two got 503. No server was ever overbooked.
2. Desired capacity rose to 2 at **7 s**. Server 2 was ready at **106 s**, and burst-1 got it at **110 s**.
3. That used the new spare, so server 3 was requested at 111 s. It registered at about 218 s, and **burst-2 got it at 218 s**. (The timeline samples every 5 s, so it shows the server a few seconds later.)
4. Server 4 (the new spare) was ready at 310 s. Games ended at 284 s, and the fleet was back to 1 at 557 s.
5. On the timeline, reserved slots step up 30,000 → 60,000 → 90,000 as each server appears. They drop to **9** when the games start (3 games × 3 real players), then to 0 when they end.

This is the clearest picture of the main limitation (see Findings): **the hosts were served one server boot at a time.**

## S9 max: two games at the maximum size (30,000 slots), one with 300 real players

![max timeline](charts/S9_max_timeline.png)
![max host delay](charts/S9_max_host_delay.png)
![max cloudwatch](charts/S9_max_cloudwatch.png)

**What happened:**
1. **t = 0:** max-1 (30,000 slots) took the one server in **0.4 s**, and **300 bots joined in 4.4 s**. Server 2 was requested at 4 s.
2. **t = 20 s:** max-2 arrived and got 503 until server 2 registered at 104 s. It was placed at 107 s, a **87 s** wait.
3. Server 3 (the new spare) was ready at 215 s. Peak: 2 busy + 1 spare.
4. When the games started, each reservation shrank to its real player count: 30,000 → 300 and 30,000 → 3. The games ended at 176 s, and the fleet was back to 1 server at 423 s.

**Limits of this test:** each game reserved the maximum 30,000 slots, which is what drives scaling, but only 300 real WebSockets were connected from the laptop. Holding 30,000 real connections needs the load-generator instances and a load tool, which aren't in the repository.

## Findings

1. **Scaling behaves as designed.**
   - **Packing:** games packed onto the fewest servers.
   - **Placement races:** concurrent placements never overbooked a server.
   - **Spare server:** the spare was replaced every time it was used.
   - **Reservations:** they shrank to the real player count at start.
   - **Scale-in:** the fleet always returned to 1 server about 2–4 minutes after the last game ended (120 s drain plus one termination per minute).
2. **A new server takes about 100 s to be ready (89–161 s).** In the timeline it's InService 6–38 s after it's requested. The remaining 80–120 s is the boot script: installing Docker, pulling the game server image from ECR, starting it and registering. Building a machine image (AMI) with Docker and the image already on it would remove most of that.
3. **Bigger bursts are served one server at a time.** The Fleet Manager only keeps 1 spare and doesn't know how many hosts are waiting after a 503. So it adds one server, waits about 100 s for it, then adds the next. The third burst host and the gradual game 5 waited about 3.6 minutes. That's under the suite's 420 s limit, but long for a host.
   - **Simplest fix:** keep 2 spares (`spare_servers = 2`).
   - **Better fix:** have the Directory include the requested slots when it reports `NO_CAPACITY`, so the Fleet Manager can launch enough servers at once.
4. **Waiting hosts aren't served in order.** Whoever retries first after a server appears wins (gradual game 5 waited 217 s while later games got in). A simple queue, or shorter retry intervals for hosts that have waited longer, would make it fairer.
5. **Reading the CloudWatch charts:**
   - **Pending shows 0** because instances are only pending for a few seconds, which disappears in 1-minute averages. The 5-second timeline shows it.
   - **CPU spikes (up to about 18%)** happen while new servers boot and pull the image. Serving the games themselves used almost no CPU.
   - **The last minute of each scenario** isn't in CloudWatch yet, because points arrive 1–2 minutes late.

## Data files

| File | Contents |
|---|---|
| `measurements.jsonl` | every measurement, one JSON object per line |
| `outcomes.json` | pass/fail and duration of each test |
| `run.json` | run info, including the clock calibration (start and end) |
| `scaling/{gradual,burst,max}.json` | each host's timings, the 5-second fleet timeline, CloudWatch series, Auto Scaling activities and each scenario's own clock calibration |
| `report_generated.md` | the plain report the suite generated automatically |
