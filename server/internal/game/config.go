package game

import (
	"os"
	"strconv"
	"time"
)

// Config holds the gameplay settings (specs/gameplay-websocket.yaml, x-configuration).
type Config struct {
	StrictTiming     bool          // false skips the "responseMs is plausible" check, so bots can send any value
	AnswerGrace      time.Duration // a question closes at timeLimit + this
	ResponseSlack    time.Duration // responseMs may exceed server-side elapsed time by this much
	LobbyTick        time.Duration // `lobby` message period
	ProgressInterval time.Duration // minimum gap between `progress` messages
	ResultsTopN      int           // rows written to Results
	TerminalTTLSec   int64         // how long ended games and results are kept
	FinishBackoffs   []time.Duration
	StoreTimeout     time.Duration // per DynamoDB call
	HostTimeout      time.Duration // host gone this long: HOST_TIMEOUT
	LobbyIdle        time.Duration // no join and no host command this long: LOBBY_TIMEOUT
}

// DefaultConfig returns the defaults from the spec.
func DefaultConfig() Config {
	return Config{
		StrictTiming:     true,
		AnswerGrace:      1000 * time.Millisecond,
		ResponseSlack:    500 * time.Millisecond,
		LobbyTick:        1000 * time.Millisecond,
		ProgressInterval: 500 * time.Millisecond,
		ResultsTopN:      100,
		TerminalTTLSec:   7 * 24 * 3600,
		FinishBackoffs:   []time.Duration{time.Second, 2 * time.Second, 4 * time.Second, 8 * time.Second, 16 * time.Second},
		StoreTimeout:     10 * time.Second,
		HostTimeout:      600 * time.Second,
		LobbyIdle:        1800 * time.Second,
	}
}

// ConfigFromEnv applies STRICT_TIMING, ANSWER_GRACE_MS, RESPONSE_SLACK_MS,
// LOBBY_TICK_MS, PROGRESS_INTERVAL_MS, RESULTS_TOP_N, TERMINAL_TTL_SEC,
// HOST_TIMEOUT_SEC and LOBBY_IDLE_TIMEOUT_SEC.
func ConfigFromEnv() Config {
	c := DefaultConfig()
	if os.Getenv("STRICT_TIMING") == "false" {
		c.StrictTiming = false
	}
	c.AnswerGrace = envMs("ANSWER_GRACE_MS", c.AnswerGrace)
	c.ResponseSlack = envMs("RESPONSE_SLACK_MS", c.ResponseSlack)
	c.LobbyTick = envMs("LOBBY_TICK_MS", c.LobbyTick)
	c.ProgressInterval = envMs("PROGRESS_INTERVAL_MS", c.ProgressInterval)
	c.ResultsTopN = int(envInt("RESULTS_TOP_N", int64(c.ResultsTopN)))
	c.TerminalTTLSec = envInt("TERMINAL_TTL_SEC", c.TerminalTTLSec)
	c.HostTimeout = time.Duration(envInt("HOST_TIMEOUT_SEC", int64(c.HostTimeout.Seconds()))) * time.Second
	c.LobbyIdle = time.Duration(envInt("LOBBY_IDLE_TIMEOUT_SEC", int64(c.LobbyIdle.Seconds()))) * time.Second
	return c
}

func envInt(name string, def int64) int64 {
	if v := os.Getenv(name); v != "" {
		if n, err := strconv.ParseInt(v, 10, 64); err == nil && n >= 0 {
			return n
		}
	}
	return def
}

func envMs(name string, def time.Duration) time.Duration {
	return time.Duration(envInt(name, def.Milliseconds())) * time.Millisecond
}
