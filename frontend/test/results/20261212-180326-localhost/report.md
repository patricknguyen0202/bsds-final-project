# System test report: localhost

- Directory: `http://localhost:3000`
- Quiz: `cs6650-week1` · git `6684e1d`
- Run: 2026-12-12T18:03:37 → 2026-12-12T18:03:39
- Clock: this machine's clock ran at 1.000× real time (wall clock -6 ms off); every timing below is corrected against NTP (time.cloudflare.com). End-of-run check: 1.000×

![summary](charts/00_summary.png)

| ID | Feature | Pass condition | Result | Key numbers | Charts |
|---|---|---|---|---|---|
| EH1 | Join errors | Each refused join gets error with the right code and status, echoes reqId and requestType, and closes with 1000: USERNAME_TAKEN (case-insensitive), INVALID_USERNAME, GAME_FULL at maxPlayers, JOINING_CLOSED after start; checks run in the spec's order; refused joins take no slot | ✅ passed | 13 refused: GAME_FULL ×1, INVALID_USERNAME ×5, JOINING_CLOSED ×3, USERNAME_TAKEN ×4; median 0.1 ms | [1](charts/EH1_errors.png) |
| EH2 | Answer errors | Each refused answer gets error with the right code and status and the socket stays open: WRONG_QUESTION, ALREADY_ANSWERED, INVALID_RESPONSE_TIME when responseMs > elapsed + 500 (STRICT_TIMING on) or < 0; within the slack is accepted; refused answers are not counted | ✅ passed | 8 refused: ALREADY_ANSWERED ×2, INVALID_RESPONSE_TIME ×3, WRONG_QUESTION ×3; median 0.2 ms | [1](charts/EH2_errors.png) |

## All charts

![EH1_errors.png](charts/EH1_errors.png)

![EH2_errors.png](charts/EH2_errors.png)

