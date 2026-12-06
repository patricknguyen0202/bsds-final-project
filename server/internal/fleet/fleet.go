// Package fleet is the Fleet Manager: the control plane autoscaler for the
// game servers. specs/fleet-manager.yaml is the contract; the DynamoDB writes
// are W5, W6 and W7 in docs/data-storage-spec.md.
//
// One Run is one full reconcile, in the spec's order:
//
//  1. dead servers: stale heartbeat -> DEAD, terminate (the ASG replaces
//     it), fail its games;
//  2. stuck instances: never registered within BootTimeout -> terminate;
//  3. expire games still CREATED after ClaimTimeout and release their slots;
//  4. record emptySince on empty servers;
//  5. scale out to keep Spare empty servers;
//  6. scale in, at most ScaleInPerRun servers, empty for EmptyBeforeDrain;
//  7. cleanup of rows whose instances are gone or half-removed.
//
// Every write is conditional, so a run that repeats, overlaps another run or
// races the Directory can only see a write fail, never corrupt state. Failed
// items are recorded and the next run (a minute later) tries again.
package fleet

import (
	"context"
	"fmt"
	"sort"
	"time"
)

// Server status values (data spec: Servers table).
const (
	StatusActive   = "ACTIVE"
	StatusDraining = "DRAINING"
	StatusDead     = "DEAD"
)

// Game status values (data spec: Games table).
const (
	GameCreated = "CREATED"
	GameLobby   = "LOBBY"
	GamePlaying = "PLAYING"
)

// Server is one row of the Servers table, as far as the Fleet Manager needs it.
type Server struct {
	ID          string
	Status      string
	Capacity    int
	Reserved    int
	HeartbeatAt int64 // epoch seconds
	EmptySince  int64 // epoch seconds; 0 when the attribute is absent
}

// Game is one row of the Games table, as far as the Fleet Manager needs it.
type Game struct {
	Pin           string
	ServerID      string
	Status        string
	ReservedSlots int
	CreatedAt     int64
}

// Instance is an instance of the Auto Scaling group.
type Instance struct {
	ID    string
	State string // ASG lifecycle state: Pending, InService, Terminating, ...
}

// Group is the game server Auto Scaling group.
type Group struct {
	Name              string
	Desired, Min, Max int
	Instances         []Instance
}

// Store is the Fleet Manager's DynamoDB access. Methods that write return
// applied=false (and no error) when their condition fails.
type Store interface {
	ListServers(ctx context.Context) ([]Server, error)
	// UnclaimedGames queries the status index for CREATED games created at or
	// before createdBefore. The index can be stale.
	UnclaimedGames(ctx context.Context, createdBefore int64) ([]Game, error)
	// GetGame is a strongly consistent read; found=false if the row is gone.
	GetGame(ctx context.Context, pin string) (g Game, found bool, err error)
	// OpenGames lists the server's games in CREATED, LOBBY or PLAYING.
	OpenGames(ctx context.Context, serverID string) ([]Game, error)

	MarkDead(ctx context.Context, serverID string, heartbeatBefore int64) (bool, error) // W7a
	FailGame(ctx context.Context, pin, serverID string, now, ttl int64) (bool, error)   // W7b
	ExpireGame(ctx context.Context, g Game, now, ttl int64) (bool, error)               // W5
	MarkEmpty(ctx context.Context, serverID string, now int64) (bool, error)            // W6 emptySince
	Drain(ctx context.Context, serverID string, emptyBefore int64) (bool, error)        // W6 DRAINING
	DeleteServer(ctx context.Context, serverID, status string) (bool, error)            // DRAINING or DEAD rows
}

// Scaler is the Fleet Manager's Auto Scaling and EC2 access.
type Scaler interface {
	Describe(ctx context.Context) (Group, error)
	// LaunchTimes returns the EC2 launch time of each instance.
	LaunchTimes(ctx context.Context, ids []string) (map[string]time.Time, error)
	SetDesired(ctx context.Context, n int) error
	// Terminate works on scale-in-protected instances. decrement=false lets
	// the group launch a replacement; decrement=true shrinks it.
	Terminate(ctx context.Context, instanceID string, decrement bool) error
}

// Config is the spec's `configuration` section (table names live in Tables).
type Config struct {
	Spare            int           // SPARE_SERVERS, K
	MaxServers       int           // MAX_SERVERS; 0 means the group's MaxSize
	HeartbeatDead    time.Duration // HEARTBEAT_DEAD_SEC; same value as the Directory's HEARTBEAT_FRESH_SEC
	BootTimeout      time.Duration // BOOT_TIMEOUT_SEC
	EmptyBeforeDrain time.Duration // EMPTY_BEFORE_DRAIN_SEC
	ClaimTimeout     time.Duration // CLAIM_TIMEOUT_SEC
	ScaleInPerRun    int           // SCALE_IN_PER_RUN
	TerminalTTL      time.Duration // TERMINAL_TTL_SEC
	DryRun           bool          // DRY_RUN
}

// DefaultConfig returns the spec's defaults.
func DefaultConfig() Config {
	return Config{
		Spare:            1,
		HeartbeatDead:    30 * time.Second,
		BootTimeout:      10 * time.Minute,
		EmptyBeforeDrain: 10 * time.Minute,
		ClaimTimeout:     10 * time.Minute,
		ScaleInPerRun:    1,
		TerminalTTL:      7 * 24 * time.Hour,
	}
}

// Triggers (RunSummary.trigger).
const (
	TriggerScheduled = "scheduled"
	TriggerDirectory = "directory"
	TriggerManual    = "manual"
)

// Invocation is what started a run.
type Invocation struct {
	Trigger string
	Reason  string // DirectoryEvent.reason, if any
	DryRun  *bool  // ManualEvent.dryRun; nil means use Config.DryRun
}

// Action types (spec: components.schemas.Action).
const (
	ActMarkDead         = "MARK_DEAD"
	ActFailGame         = "FAIL_GAME"
	ActTerminateDead    = "TERMINATE_DEAD"
	ActTerminateStuck   = "TERMINATE_STUCK"
	ActExpireGame       = "EXPIRE_GAME"
	ActSetEmptySince    = "SET_EMPTY_SINCE"
	ActScaleOut         = "SCALE_OUT"
	ActDrain            = "DRAIN"
	ActTerminateDrained = "TERMINATE_DRAINED"
	ActDeleteRow        = "DELETE_ROW"
)

// Action is one change the run made (or would make, in a dry run).
type Action struct {
	Type   string `json:"type"`
	Target string `json:"target"`
	Detail string `json:"detail,omitempty"`
	DryRun bool   `json:"dryRun,omitempty"`
}

// RunError is one failed step item. The run continues after it.
type RunError struct {
	Step    int    `json:"step"`
	Target  string `json:"target,omitempty"`
	Message string `json:"message"`
}

// FleetCounts is the fleet as the run saw it after steps 1 and 2. Pending
// includes replacements for instances this run terminated without decrement
// and launches the group has not started yet (desired > instances).
type FleetCounts struct {
	ActiveEmpty int `json:"activeEmpty"`
	ActiveBusy  int `json:"activeBusy"`
	Draining    int `json:"draining"`
	Dead        int `json:"dead"`
	Pending     int `json:"pending"`
	Stuck       int `json:"stuck"`
}

// RunSummary is the spec's return value and log line.
type RunSummary struct {
	RunAt         int64       `json:"runAt"`
	Trigger       string      `json:"trigger"`
	Reason        *string     `json:"reason"`
	DryRun        bool        `json:"dryRun"`
	Fleet         FleetCounts `json:"fleet"`
	DesiredBefore int         `json:"desiredBefore"`
	DesiredAfter  int         `json:"desiredAfter"`
	Actions       []Action    `json:"actions"`
	Errors        []RunError  `json:"errors"`
	Warnings      []string    `json:"warnings,omitempty"`
}

// Count returns how many actions of the given type the run recorded.
func (s *RunSummary) Count(actionType string) int {
	n := 0
	for _, a := range s.Actions {
		if a.Type == actionType {
			n++
		}
	}
	return n
}

// Manager runs the Fleet Manager logic.
type Manager struct {
	Store  Store
	Scaler Scaler
	Config Config
	Now    func() time.Time // nil means time.Now
}

// placeable are the lifecycle states the spec counts as group instances.
var placeable = map[string]bool{"Pending": true, "Pending:Wait": true, "Pending:Proceed": true, "InService": true}

// reconcile holds the state of one run.
type reconcile struct {
	ctx context.Context
	m   *Manager
	cfg Config
	now int64
	sum *RunSummary
}

func (r *reconcile) fail(step int, target string, err error) {
	r.sum.Errors = append(r.sum.Errors, RunError{Step: step, Target: target, Message: err.Error()})
}

func (r *reconcile) warn(format string, a ...any) {
	r.sum.Warnings = append(r.sum.Warnings, fmt.Sprintf(format, a...))
}

// do performs one write, or only records it in a dry run. It returns whether
// the change happened (or would have).
func (r *reconcile) do(step int, typ, target, detail string, write func() (bool, error)) bool {
	if r.sum.DryRun {
		r.sum.Actions = append(r.sum.Actions, Action{Type: typ, Target: target, Detail: detail, DryRun: true})
		return true
	}
	applied, err := write()
	if err != nil {
		r.fail(step, target, fmt.Errorf("%s: %w", typ, err))
		return false
	}
	if applied {
		r.sum.Actions = append(r.sum.Actions, Action{Type: typ, Target: target, Detail: detail})
	}
	return applied
}

// terminate wraps Scaler.Terminate for do.
func (r *reconcile) terminate(id string, decrement bool) func() (bool, error) {
	return func() (bool, error) { return true, r.m.Scaler.Terminate(r.ctx, id, decrement) }
}

// Run does one reconcile. It returns an error only when the fleet cannot be
// read at all (no Servers scan or no group); everything else is recorded in
// RunSummary.Errors.
func (m *Manager) Run(ctx context.Context, inv Invocation) (RunSummary, error) {
	start := time.Now()
	if m.Now != nil {
		start = m.Now()
	}
	cfg := m.Config
	now := start.Unix()
	sum := RunSummary{RunAt: now, Trigger: inv.Trigger, DryRun: cfg.DryRun, Actions: []Action{}, Errors: []RunError{}}
	if sum.Trigger == "" {
		sum.Trigger = TriggerScheduled
	}
	if inv.Reason != "" {
		reason := inv.Reason
		sum.Reason = &reason
	}
	if inv.DryRun != nil {
		sum.DryRun = *inv.DryRun
	}
	r := &reconcile{ctx: ctx, m: m, cfg: cfg, now: now, sum: &sum}

	// Inputs.
	servers, err := m.Store.ListServers(ctx)
	if err != nil {
		return sum, fmt.Errorf("scan servers: %w", err)
	}
	group, err := m.Scaler.Describe(ctx)
	if err != nil {
		return sum, fmt.Errorf("describe auto scaling group: %w", err)
	}
	sum.DesiredBefore, sum.DesiredAfter = group.Desired, group.Desired

	rows := make(map[string]*Server, len(servers))
	for i := range servers {
		rows[servers[i].ID] = &servers[i]
	}
	inGroup := map[string]bool{} // group instances as read, before this run's terminations
	for _, in := range group.Instances {
		if placeable[in.State] {
			inGroup[in.ID] = true
		}
	}
	gone := map[string]bool{} // instances this run terminated
	replacements := 0         // terminated without decrement: the group launches one each

	var rowless []string
	for id := range inGroup {
		if rows[id] == nil {
			rowless = append(rowless, id)
		}
	}
	sort.Strings(rowless)
	var pending, stuck []string
	if len(rowless) > 0 {
		launched, err := m.Scaler.LaunchTimes(ctx, rowless)
		if err != nil {
			r.fail(2, "", fmt.Errorf("describe instances: %w", err))
		}
		bootCutoff := start.Add(-cfg.BootTimeout)
		for _, id := range rowless {
			if t, ok := launched[id]; ok && !t.After(bootCutoff) {
				stuck = append(stuck, id)
			} else {
				pending = append(pending, id) // includes unknown launch times
			}
		}
	}

	// Step 1: dead servers.
	deadCutoff := start.Add(-cfg.HeartbeatDead).Unix()
	ttl := start.Add(cfg.TerminalTTL).Unix()
	for _, s := range servers {
		s := rows[s.ID]
		switch {
		case (s.Status == StatusActive || s.Status == StatusDraining) && s.HeartbeatAt < deadCutoff:
			if !r.do(1, ActMarkDead, s.ID, "", func() (bool, error) { return m.Store.MarkDead(ctx, s.ID, deadCutoff) }) {
				continue // a heartbeat arrived first, or the write failed
			}
			s.Status = StatusDead
			if inGroup[s.ID] {
				if r.do(1, ActTerminateDead, s.ID, "no decrement", r.terminate(s.ID, false)) {
					gone[s.ID] = true
					replacements++
				}
			}
			r.failGames(s.ID, ttl)

		case s.Status == StatusDead:
			// Finish a run that stopped halfway; both writes are conditional.
			r.failGames(s.ID, ttl)
			if inGroup[s.ID] && !gone[s.ID] {
				if r.do(1, ActTerminateDead, s.ID, "no decrement, retry", r.terminate(s.ID, false)) {
					gone[s.ID] = true
					replacements++
				}
			}
		}
	}

	// Step 2: stuck instances.
	for _, id := range stuck {
		if r.do(2, ActTerminateStuck, id, "no Servers row after boot timeout", r.terminate(id, false)) {
			gone[id] = true
			replacements++
		}
	}

	// Step 3: expire unclaimed games.
	unclaimed, err := m.Store.UnclaimedGames(ctx, start.Add(-cfg.ClaimTimeout).Unix())
	if err != nil {
		r.fail(3, "", fmt.Errorf("query unclaimed games: %w", err))
	}
	for _, candidate := range unclaimed {
		g, found, err := m.Store.GetGame(ctx, candidate.Pin)
		if err != nil {
			r.fail(3, candidate.Pin, fmt.Errorf("get game: %w", err))
			continue
		}
		if !found || g.Status != GameCreated {
			continue
		}
		server := rows[g.ServerID]
		if server == nil || server.Status == StatusDead {
			continue // step 1 fails this game (W7b)
		}
		detail := fmt.Sprintf("release %d slots on %s", g.ReservedSlots, g.ServerID)
		if r.do(3, ActExpireGame, g.Pin, detail, func() (bool, error) { return m.Store.ExpireGame(ctx, g, now, ttl) }) {
			server.Reserved -= g.ReservedSlots // so it can count as empty below
		}
	}

	// Fleet as it stands now.
	fresh := func(s *Server) bool { return s.HeartbeatAt >= deadCutoff }
	var activeEmpty []*Server
	for _, s := range servers {
		s := rows[s.ID]
		switch {
		case s.Status == StatusActive && fresh(s) && s.Reserved <= 0:
			activeEmpty = append(activeEmpty, s)
		case s.Status == StatusActive && fresh(s):
			sum.Fleet.ActiveBusy++
		case s.Status == StatusDraining:
			sum.Fleet.Draining++
		case s.Status == StatusDead:
			sum.Fleet.Dead++
		}
		if !inGroup[s.ID] && s.Status == StatusActive && fresh(s) {
			r.warn("row %s is ACTIVE but not an instance of %s; left alone", s.ID, group.Name)
		}
	}
	pendingCount := len(pending) + replacements
	if notLaunched := group.Desired - len(group.Instances); notLaunched > 0 {
		pendingCount += notLaunched
	}
	sum.Fleet.ActiveEmpty = len(activeEmpty)
	sum.Fleet.Pending = pendingCount
	sum.Fleet.Stuck = len(stuck)

	// Step 4: record emptySince.
	for _, s := range activeEmpty {
		if s.EmptySince != 0 {
			continue
		}
		if r.do(4, ActSetEmptySince, s.ID, "", func() (bool, error) { return m.Store.MarkEmpty(ctx, s.ID, now) }) {
			s.EmptySince = now
		}
	}

	// Step 5: scale out.
	maxServers := group.Max
	if cfg.MaxServers > 0 {
		maxServers = cfg.MaxServers
	}
	drained := map[string]bool{}
	if missing := cfg.Spare - (len(activeEmpty) + pendingCount); missing > 0 {
		newDesired := group.Desired + missing
		if newDesired >= maxServers {
			newDesired = maxServers
			r.warn("fleet is at its cap of %d servers", maxServers)
		}
		if newDesired > group.Desired {
			detail := fmt.Sprintf("desired %d -> %d", group.Desired, newDesired)
			if r.do(5, ActScaleOut, group.Name, detail, func() (bool, error) {
				return true, m.Scaler.SetDesired(ctx, newDesired)
			}) {
				sum.DesiredAfter = newDesired
			}
		}
	} else if pendingCount == 0 && len(activeEmpty) > cfg.Spare {
		// Step 6: scale in, oldest empty first.
		drainCutoff := start.Add(-cfg.EmptyBeforeDrain).Unix()
		var candidates []*Server
		for _, s := range activeEmpty {
			if inGroup[s.ID] && s.EmptySince != 0 && s.EmptySince <= drainCutoff {
				candidates = append(candidates, s)
			}
		}
		sort.Slice(candidates, func(i, j int) bool {
			if candidates[i].EmptySince != candidates[j].EmptySince {
				return candidates[i].EmptySince < candidates[j].EmptySince
			}
			return candidates[i].ID < candidates[j].ID
		})
		desired, empty, removed := group.Desired, len(activeEmpty), 0
		for _, s := range candidates {
			if removed >= cfg.ScaleInPerRun || empty <= cfg.Spare || desired <= group.Min {
				break
			}
			if !r.do(6, ActDrain, s.ID, "", func() (bool, error) { return m.Store.Drain(ctx, s.ID, drainCutoff) }) {
				continue // a game was just placed there
			}
			s.Status = StatusDraining
			drained[s.ID] = true
			detail := fmt.Sprintf("desired %d -> %d", desired, desired-1)
			if !r.do(6, ActTerminateDrained, s.ID, detail, r.terminate(s.ID, true)) {
				continue // the row stays DRAINING; step 7 of a later run retries
			}
			desired--
			empty--
			removed++
			r.do(6, ActDeleteRow, s.ID, "", func() (bool, error) { return m.Store.DeleteServer(ctx, s.ID, StatusDraining) })
		}
		sum.DesiredAfter = desired
	}

	// Step 7: cleanup.
	for _, s := range servers {
		s := rows[s.ID]
		switch {
		case s.Status == StatusDraining && s.Reserved <= 0 && !drained[s.ID]:
			if inGroup[s.ID] {
				detail := fmt.Sprintf("desired %d -> %d, left DRAINING by an earlier run", sum.DesiredAfter, sum.DesiredAfter-1)
				if sum.DesiredAfter > group.Min && r.do(7, ActTerminateDrained, s.ID, detail, r.terminate(s.ID, true)) {
					sum.DesiredAfter--
				}
			} else {
				r.do(7, ActDeleteRow, s.ID, "", func() (bool, error) { return m.Store.DeleteServer(ctx, s.ID, StatusDraining) })
			}
		case s.Status == StatusDead && !inGroup[s.ID]:
			r.do(7, ActDeleteRow, s.ID, "", func() (bool, error) { return m.Store.DeleteServer(ctx, s.ID, StatusDead) })
		}
	}
	return sum, nil
}

// failGames is W7b for every open game of a dead server.
func (r *reconcile) failGames(serverID string, ttl int64) {
	games, err := r.m.Store.OpenGames(r.ctx, serverID)
	if err != nil {
		r.fail(1, serverID, fmt.Errorf("query games: %w", err))
		return
	}
	for _, g := range games {
		r.do(1, ActFailGame, g.Pin, "server "+serverID, func() (bool, error) {
			return r.m.Store.FailGame(r.ctx, g.Pin, serverID, r.now, ttl)
		})
	}
}
