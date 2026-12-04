// Package fleet is the Fleet Manager: the autoscaler and janitor for the game
// server fleet (api.yaml x-internal, docs/data-storage-spec.md W5, W6, W7).
//
// One Run does, in order:
//
//  1. expire games whose host never claimed them (W5, Fleet Manager row);
//  2. mark servers with stale heartbeats DEAD, fail their games and terminate
//     them so the ASG replaces them (W7);
//  3. stamp emptySince on servers that just became empty (W6);
//  4. scale out until there are Spare empty servers, counting ones still
//     booting;
//  5. scale in: drain and terminate empty servers beyond Spare that have been
//     empty for EmptyGrace (W6).
//
// Every write is conditional, so a Run that races the Directory, a game server
// or another Run never breaks an invariant. The Lambda still runs with a
// concurrency of 1 so two Runs do not both decide to add the same server.
package fleet

import (
	"context"
	"fmt"
	"sort"
	"time"
)

// Server status values (spec: Servers table).
const (
	StatusActive   = "ACTIVE"
	StatusDraining = "DRAINING"
	StatusDead     = "DEAD"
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

// Instance is an ASG instance that is not terminating.
type Instance struct {
	ID         string
	State      string // ASG lifecycle state: Pending, InService, ...
	LaunchedAt time.Time
}

// Group is the game server Auto Scaling group.
type Group struct {
	Desired, Min, Max int
	Instances         []Instance
}

// Store is the Fleet Manager's DynamoDB access.
type Store interface {
	ListServers(ctx context.Context) ([]Server, error)
	// ExpireUnclaimed expires CREATED games created at or before createdBefore
	// and releases their slots (W5). It returns how many it expired.
	ExpireUnclaimed(ctx context.Context, createdBefore, now int64) (int, error)
	// MarkDead is W7a. false means the condition failed: a heartbeat landed,
	// or the row is already DEAD or gone.
	MarkDead(ctx context.Context, serverID string, heartbeatBefore int64) (bool, error)
	// FailGames is W7b for every open game of the server. It returns how many
	// it failed.
	FailGames(ctx context.Context, serverID string, now int64) (int, error)
	// MarkEmpty sets emptySince (W6). false means it was not ACTIVE and empty,
	// or emptySince was already set.
	MarkEmpty(ctx context.Context, serverID string, now int64) (bool, error)
	// Drain is the DRAINING transition (W6). false means the server took a
	// game, was not empty long enough, or is no longer ACTIVE.
	Drain(ctx context.Context, serverID string, emptyBefore int64) (bool, error)
	// DeleteServer removes the row if it still has this status (and, for
	// DRAINING, reserved = 0). A failed condition is not an error.
	DeleteServer(ctx context.Context, serverID, status string) error
}

// Scaler is the Fleet Manager's Auto Scaling access.
type Scaler interface {
	Describe(ctx context.Context) (Group, error)
	SetDesired(ctx context.Context, n int) error
	// Terminate terminates one instance. decrement=false lets the ASG launch a
	// replacement (dead server); decrement=true shrinks the group (scale-in).
	Terminate(ctx context.Context, instanceID string, decrement bool) error
}

// Config holds the Fleet Manager's thresholds.
type Config struct {
	// Spare is K: how many empty servers to keep ready for new games.
	Spare int
	// Fresh is how recent a heartbeat must be for the Directory to place a
	// game on the server (api.yaml: < 30 s). Only fresh servers count as spare.
	Fresh time.Duration
	// DeadAfter is when a server is declared DEAD and its games FAILED. Longer
	// than Fresh, so a short network blip only pauses placement.
	DeadAfter time.Duration
	// ClaimTimeout is when an unclaimed game expires (api.yaml claimBy).
	ClaimTimeout time.Duration
	// EmptyGrace is how long a server must stay empty before scale-in.
	EmptyGrace time.Duration
	// BootGrace is how long an instance may run without registering before it
	// is treated as broken and replaced.
	BootGrace time.Duration
}

// DefaultConfig returns the values agreed for the project.
func DefaultConfig() Config {
	return Config{
		Spare:        1,
		Fresh:        30 * time.Second,
		DeadAfter:    60 * time.Second,
		ClaimTimeout: 10 * time.Minute,
		EmptyGrace:   10 * time.Minute,
		BootGrace:    10 * time.Minute,
	}
}

// Report says what one Run saw and did. It is logged as JSON.
type Report struct {
	ExpiredGames  int      `json:"expiredGames"`
	DeadServers   []string `json:"deadServers,omitempty"`
	FailedGames   int      `json:"failedGames"`
	MarkedEmpty   int      `json:"markedEmpty"`
	Servers       int      `json:"servers"`
	Spare         int      `json:"spare"`
	Booting       int      `json:"booting"`
	DesiredBefore int      `json:"desiredBefore"`
	DesiredAfter  int      `json:"desiredAfter"`
	Drained       []string `json:"drained,omitempty"`
	Replaced      []string `json:"replacedUnregistered,omitempty"`
	Deleted       []string `json:"deletedRows,omitempty"`
	Errors        []string `json:"errors,omitempty"`
}

// Manager runs the Fleet Manager logic.
type Manager struct {
	Store  Store
	Scaler Scaler
	Config Config
	Now    func() time.Time // nil means time.Now
}

// Run does one pass. It returns an error only when it cannot read the fleet;
// failed individual writes are listed in Report.Errors and retried next run.
func (m *Manager) Run(ctx context.Context) (Report, error) {
	now := time.Now()
	if m.Now != nil {
		now = m.Now()
	}
	cfg := m.Config
	var r Report
	fail := func(format string, a ...any) { r.Errors = append(r.Errors, fmt.Sprintf(format, a...)) }

	// 1. Unclaimed games first, so the slots they release count as free below.
	n, err := m.Store.ExpireUnclaimed(ctx, now.Add(-cfg.ClaimTimeout).Unix(), now.Unix())
	r.ExpiredGames = n
	if err != nil {
		fail("expire unclaimed games: %v", err)
	}

	servers, err := m.Store.ListServers(ctx)
	if err != nil {
		return r, fmt.Errorf("list servers: %w", err)
	}
	group, err := m.Scaler.Describe(ctx)
	if err != nil {
		return r, fmt.Errorf("describe auto scaling group: %w", err)
	}
	r.Servers = len(servers)
	r.DesiredBefore, r.DesiredAfter = group.Desired, group.Desired

	live := make(map[string]Instance, len(group.Instances))
	for _, in := range group.Instances {
		live[in.ID] = in
	}
	registered := make(map[string]bool, len(servers))
	// Instances terminated without decrement: the ASG launches a replacement
	// for each, which will register as an empty server.
	replacements := 0

	// 2. Dead servers and rows left over from earlier runs.
	deadCutoff := now.Add(-cfg.DeadAfter).Unix()
	for i := range servers {
		s := &servers[i]
		registered[s.ID] = true
		_, inGroup := live[s.ID]

		switch {
		case (s.Status == StatusActive || s.Status == StatusDraining) && s.HeartbeatAt < deadCutoff:
			ok, err := m.Store.MarkDead(ctx, s.ID, deadCutoff)
			if err != nil {
				fail("mark %s dead: %v", s.ID, err)
				continue
			}
			if !ok {
				continue // a heartbeat landed first; the server is alive
			}
			s.Status = StatusDead
			r.DeadServers = append(r.DeadServers, s.ID)
			failed, err := m.Store.FailGames(ctx, s.ID, now.Unix())
			r.FailedGames += failed
			if err != nil {
				fail("fail games of %s: %v", s.ID, err)
			}
			if inGroup {
				if err := m.Scaler.Terminate(ctx, s.ID, false); err != nil {
					fail("terminate dead %s: %v", s.ID, err)
				} else {
					delete(live, s.ID)
					replacements++
				}
			}

		case s.Status == StatusDead:
			// Marked dead earlier. Finish whatever did not happen then.
			failed, err := m.Store.FailGames(ctx, s.ID, now.Unix())
			r.FailedGames += failed
			if err != nil {
				fail("fail games of %s: %v", s.ID, err)
			}
			if inGroup {
				if err := m.Scaler.Terminate(ctx, s.ID, false); err != nil {
					fail("terminate dead %s: %v", s.ID, err)
				} else {
					delete(live, s.ID)
					replacements++
				}
			} else if err := m.Store.DeleteServer(ctx, s.ID, StatusDead); err != nil {
				fail("delete dead row %s: %v", s.ID, err)
			} else {
				r.Deleted = append(r.Deleted, s.ID)
			}

		case s.Status == StatusDraining && !inGroup:
			// Terminated by an earlier scale-in whose delete failed.
			if err := m.Store.DeleteServer(ctx, s.ID, StatusDraining); err != nil {
				fail("delete drained row %s: %v", s.ID, err)
			} else {
				r.Deleted = append(r.Deleted, s.ID)
			}
		}
	}

	// 3. Stamp emptySince on servers that just became empty.
	for i := range servers {
		s := &servers[i]
		if s.Status != StatusActive || s.Reserved != 0 || s.EmptySince != 0 {
			continue
		}
		ok, err := m.Store.MarkEmpty(ctx, s.ID, now.Unix())
		if err != nil {
			fail("mark %s empty: %v", s.ID, err)
			continue
		}
		if ok {
			s.EmptySince = now.Unix()
			r.MarkedEmpty++
		}
	}

	// 4. Count what is coming: instances that have not registered yet, plus
	// launches the ASG has not started.
	booting := replacements
	if pending := group.Desired - len(group.Instances); pending > 0 {
		booting += pending
	}
	for id, in := range live {
		if registered[id] {
			continue
		}
		if now.Sub(in.LaunchedAt) > cfg.BootGrace {
			// Never registered: broken boot (image pull, crash). Replace it.
			if err := m.Scaler.Terminate(ctx, id, false); err != nil {
				fail("replace unregistered %s: %v", id, err)
			} else {
				r.Replaced = append(r.Replaced, id)
			}
		}
		booting++
	}
	r.Booting = booting

	freshCutoff := now.Add(-cfg.Fresh).Unix()
	var spares []*Server
	for i := range servers {
		s := &servers[i]
		if _, inGroup := live[s.ID]; inGroup && s.Status == StatusActive && s.Reserved == 0 && s.HeartbeatAt >= freshCutoff {
			spares = append(spares, s)
		}
	}
	r.Spare = len(spares)

	need := cfg.Spare - len(spares) - booting
	switch {
	case need > 0:
		to := group.Desired + need
		if to > group.Max {
			to = group.Max
			fail("need %d more servers but the group is at its max (%d)", need, group.Max)
		}
		if to > group.Desired {
			if err := m.Scaler.SetDesired(ctx, to); err != nil {
				fail("set desired capacity %d: %v", to, err)
			} else {
				r.DesiredAfter = to
			}
		}

	case need < 0 && booting == 0:
		// 5. Scale in, oldest empty first. Only when nothing is booting, so
		// a run never removes a server it is also waiting for.
		emptyCutoff := now.Add(-cfg.EmptyGrace).Unix()
		sort.Slice(spares, func(i, j int) bool {
			if spares[i].EmptySince != spares[j].EmptySince {
				return spares[i].EmptySince < spares[j].EmptySince
			}
			return spares[i].ID < spares[j].ID
		})
		excess, desired := -need, group.Desired
		for _, s := range spares {
			if excess == 0 || desired-1 < group.Min {
				break
			}
			if s.EmptySince == 0 || s.EmptySince > emptyCutoff {
				continue
			}
			ok, err := m.Store.Drain(ctx, s.ID, emptyCutoff)
			if err != nil {
				fail("drain %s: %v", s.ID, err)
				continue
			}
			if !ok {
				continue // took a game in the meantime
			}
			if err := m.Scaler.Terminate(ctx, s.ID, true); err != nil {
				// The row stays DRAINING; its heartbeat stops after the
				// instance goes, and step 2 cleans it up then.
				fail("terminate drained %s: %v", s.ID, err)
				continue
			}
			desired--
			excess--
			r.Drained = append(r.Drained, s.ID)
			if err := m.Store.DeleteServer(ctx, s.ID, StatusDraining); err != nil {
				fail("delete drained row %s: %v", s.ID, err)
			}
		}
		r.DesiredAfter = desired
	}
	return r, nil
}
