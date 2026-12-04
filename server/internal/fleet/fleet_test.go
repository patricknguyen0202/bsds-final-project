package fleet

import (
	"context"
	"errors"
	"reflect"
	"testing"
	"time"
)

var now = time.Unix(1_800_000_000, 0)

func ago(d time.Duration) int64 { return now.Add(-d).Unix() }

// fakeStore applies the same conditions as DynamoStore to in-memory rows.
type fakeStore struct {
	servers     map[string]*Server
	openGames   map[string]int // server ID -> open games
	expire      int            // what ExpireUnclaimed reports
	raceDead    bool           // a heartbeat lands just before MarkDead
	raceDrain   bool           // the Directory reserves just before Drain
	listErr     error
	failedGames int
	deleted     []string
}

func newStore(servers ...Server) *fakeStore {
	f := &fakeStore{servers: map[string]*Server{}, openGames: map[string]int{}}
	for i := range servers {
		s := servers[i]
		f.servers[s.ID] = &s
	}
	return f
}

func (f *fakeStore) ListServers(context.Context) ([]Server, error) {
	if f.listErr != nil {
		return nil, f.listErr
	}
	var out []Server
	for _, s := range f.servers {
		out = append(out, *s)
	}
	return out, nil
}

func (f *fakeStore) ExpireUnclaimed(context.Context, int64, int64) (int, error) { return f.expire, nil }

func (f *fakeStore) MarkDead(_ context.Context, id string, before int64) (bool, error) {
	s := f.servers[id]
	if f.raceDead || s == nil || (s.Status != StatusActive && s.Status != StatusDraining) || s.HeartbeatAt >= before {
		return false, nil
	}
	s.Status = StatusDead
	return true, nil
}

func (f *fakeStore) FailGames(_ context.Context, id string, _ int64) (int, error) {
	n := f.openGames[id]
	f.openGames[id] = 0
	f.failedGames += n
	return n, nil
}

func (f *fakeStore) MarkEmpty(_ context.Context, id string, t int64) (bool, error) {
	s := f.servers[id]
	if s == nil || s.Status != StatusActive || s.Reserved != 0 || s.EmptySince != 0 {
		return false, nil
	}
	s.EmptySince = t
	return true, nil
}

func (f *fakeStore) Drain(_ context.Context, id string, before int64) (bool, error) {
	s := f.servers[id]
	if f.raceDrain || s == nil || s.Status != StatusActive || s.Reserved != 0 || s.EmptySince == 0 || s.EmptySince > before {
		return false, nil
	}
	s.Status = StatusDraining
	return true, nil
}

func (f *fakeStore) DeleteServer(_ context.Context, id, status string) error {
	if s := f.servers[id]; s != nil && s.Status == status {
		delete(f.servers, id)
		f.deleted = append(f.deleted, id)
	}
	return nil
}

type termination struct {
	ID        string
	Decrement bool
}

type fakeScaler struct {
	group      Group
	setDesired []int
	terminated []termination
}

func (f *fakeScaler) Describe(context.Context) (Group, error) { return f.group, nil }

func (f *fakeScaler) SetDesired(_ context.Context, n int) error {
	f.setDesired = append(f.setDesired, n)
	return nil
}

func (f *fakeScaler) Terminate(_ context.Context, id string, decrement bool) error {
	f.terminated = append(f.terminated, termination{id, decrement})
	return nil
}

// group returns an ASG with the given instances, all launched long ago,
// desired = len(ids), min 1, max 6.
func group(ids ...string) Group {
	g := Group{Desired: len(ids), Min: 1, Max: 6}
	for _, id := range ids {
		g.Instances = append(g.Instances, Instance{ID: id, State: "InService", LaunchedAt: now.Add(-time.Hour)})
	}
	return g
}

// healthy is an ACTIVE server with a fresh heartbeat.
func healthy(id string, reserved int, emptySince int64) Server {
	return Server{ID: id, Status: StatusActive, Capacity: 32000, Reserved: reserved, HeartbeatAt: ago(5 * time.Second), EmptySince: emptySince}
}

func run(t *testing.T, st *fakeStore, sc *fakeScaler) Report {
	t.Helper()
	m := &Manager{Store: st, Scaler: sc, Config: DefaultConfig(), Now: func() time.Time { return now }}
	r, err := m.Run(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(r.Errors) > 0 {
		t.Fatalf("errors: %v", r.Errors)
	}
	return r
}

func TestEmptyFleetScalesOutToOneSpare(t *testing.T) {
	st, sc := newStore(), &fakeScaler{group: Group{Min: 0, Max: 6}}
	r := run(t, st, sc)
	if !reflect.DeepEqual(sc.setDesired, []int{1}) {
		t.Fatalf("SetDesired calls = %v, want [1]", sc.setDesired)
	}
	if r.DesiredAfter != 1 {
		t.Errorf("DesiredAfter = %d", r.DesiredAfter)
	}
}

func TestOneSpareIsSteadyState(t *testing.T) {
	st := newStore(healthy("i-a", 0, ago(time.Hour)))
	sc := &fakeScaler{group: group("i-a")}
	r := run(t, st, sc)
	if len(sc.setDesired)+len(sc.terminated) != 0 {
		t.Fatalf("changed the fleet: set %v, terminated %v", sc.setDesired, sc.terminated)
	}
	if r.Spare != 1 {
		t.Errorf("Spare = %d, want 1", r.Spare)
	}
}

func TestSpareUsedScalesOut(t *testing.T) {
	st := newStore(healthy("i-a", 30000, 0))
	sc := &fakeScaler{group: group("i-a")}
	run(t, st, sc)
	if !reflect.DeepEqual(sc.setDesired, []int{2}) {
		t.Fatalf("SetDesired calls = %v, want [2]", sc.setDesired)
	}
}

func TestBootingInstanceCountsAsSpare(t *testing.T) {
	st := newStore(healthy("i-a", 30000, 0))
	sc := &fakeScaler{group: group("i-a", "i-new")}
	sc.group.Instances[1].LaunchedAt = now.Add(-time.Minute) // not registered yet
	r := run(t, st, sc)
	if len(sc.setDesired) != 0 {
		t.Fatalf("scaled out again while a server is booting: %v", sc.setDesired)
	}
	if r.Booting != 1 {
		t.Errorf("Booting = %d, want 1", r.Booting)
	}
}

func TestLaunchNotStartedCountsAsBooting(t *testing.T) {
	st := newStore(healthy("i-a", 30000, 0))
	sc := &fakeScaler{group: group("i-a")}
	sc.group.Desired = 2 // the ASG has not created the instance yet
	run(t, st, sc)
	if len(sc.setDesired) != 0 {
		t.Fatalf("SetDesired = %v, want none", sc.setDesired)
	}
}

func TestUnregisteredInstanceIsReplaced(t *testing.T) {
	st := newStore(healthy("i-a", 30000, 0))
	sc := &fakeScaler{group: group("i-a", "i-stuck")} // launched an hour ago, never registered
	r := run(t, st, sc)
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-stuck", false}}) {
		t.Fatalf("terminated = %v, want i-stuck without decrement", sc.terminated)
	}
	if len(sc.setDesired) != 0 {
		t.Errorf("SetDesired = %v: the replacement already counts as booting", sc.setDesired)
	}
	if !reflect.DeepEqual(r.Replaced, []string{"i-stuck"}) {
		t.Errorf("Replaced = %v", r.Replaced)
	}
}

func TestDeadServerFailsGamesAndIsReplaced(t *testing.T) {
	dead := healthy("i-dead", 20000, 0)
	dead.HeartbeatAt = ago(2 * time.Minute)
	st := newStore(dead, healthy("i-a", 0, ago(time.Minute)))
	st.openGames["i-dead"] = 2
	sc := &fakeScaler{group: group("i-dead", "i-a")}
	r := run(t, st, sc)

	if st.servers["i-dead"].Status != StatusDead {
		t.Errorf("status = %s, want DEAD", st.servers["i-dead"].Status)
	}
	if r.FailedGames != 2 {
		t.Errorf("FailedGames = %d, want 2", r.FailedGames)
	}
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-dead", false}}) {
		t.Fatalf("terminated = %v, want i-dead without decrement", sc.terminated)
	}
	// i-a is spare and the replacement is booting: no scale-out, no scale-in.
	if len(sc.setDesired) != 0 {
		t.Errorf("SetDesired = %v", sc.setDesired)
	}
}

func TestStaleButNotDeadServerIsLeftAlone(t *testing.T) {
	slow := healthy("i-slow", 0, ago(time.Hour))
	slow.HeartbeatAt = ago(40 * time.Second) // stale for placement, not dead
	st := newStore(slow)
	sc := &fakeScaler{group: group("i-slow")}
	r := run(t, st, sc)
	if st.servers["i-slow"].Status != StatusActive || len(sc.terminated) != 0 {
		t.Fatal("a server 40 s behind was killed")
	}
	// It cannot take games right now, so a spare is added.
	if r.Spare != 0 || !reflect.DeepEqual(sc.setDesired, []int{2}) {
		t.Errorf("Spare = %d, SetDesired = %v; want 0 and [2]", r.Spare, sc.setDesired)
	}
}

func TestHeartbeatRaceKeepsServerAlive(t *testing.T) {
	dead := healthy("i-a", 1000, 0)
	dead.HeartbeatAt = ago(2 * time.Minute)
	st := newStore(dead)
	st.raceDead = true
	sc := &fakeScaler{group: group("i-a")}
	run(t, st, sc)
	if len(sc.terminated) != 0 {
		t.Fatalf("terminated %v after the heartbeat won", sc.terminated)
	}
}

func TestExtraSpareDrainedAfterGrace(t *testing.T) {
	st := newStore(
		healthy("i-old", 0, ago(30*time.Minute)),
		healthy("i-new", 0, ago(20*time.Minute)),
		healthy("i-busy", 5000, 0),
	)
	sc := &fakeScaler{group: group("i-old", "i-new", "i-busy")}
	r := run(t, st, sc)
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-old", true}}) {
		t.Fatalf("terminated = %v, want the longest-empty server with decrement", sc.terminated)
	}
	if _, ok := st.servers["i-old"]; ok {
		t.Error("drained row was not deleted")
	}
	if r.DesiredAfter != 2 {
		t.Errorf("DesiredAfter = %d, want 2", r.DesiredAfter)
	}
}

func TestExtraSpareKeptDuringGrace(t *testing.T) {
	st := newStore(healthy("i-a", 0, ago(5*time.Minute)), healthy("i-b", 0, ago(time.Hour)))
	sc := &fakeScaler{group: group("i-a", "i-b")}
	run(t, st, sc)
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-b", true}}) {
		t.Fatalf("terminated = %v, want only i-b (empty for an hour)", sc.terminated)
	}
}

func TestNewlyEmptyServerGetsEmptySinceNotDrained(t *testing.T) {
	st := newStore(healthy("i-a", 0, ago(time.Hour)), healthy("i-b", 0, 0))
	sc := &fakeScaler{group: group("i-a", "i-b")}
	r := run(t, st, sc)
	if st.servers["i-b"].EmptySince != now.Unix() {
		t.Errorf("emptySince = %d, want now", st.servers["i-b"].EmptySince)
	}
	if r.MarkedEmpty != 1 {
		t.Errorf("MarkedEmpty = %d", r.MarkedEmpty)
	}
	// i-a has been empty long enough: it is the one removed.
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-a", true}}) {
		t.Errorf("terminated = %v", sc.terminated)
	}
}

func TestDrainRaceKeepsServer(t *testing.T) {
	st := newStore(healthy("i-a", 0, ago(time.Hour)), healthy("i-b", 0, ago(time.Hour)))
	st.raceDrain = true
	sc := &fakeScaler{group: group("i-a", "i-b")}
	run(t, st, sc)
	if len(sc.terminated) != 0 {
		t.Fatalf("terminated %v although the Directory placed a game first", sc.terminated)
	}
}

func TestNoScaleInBelowMin(t *testing.T) {
	st := newStore(healthy("i-a", 0, ago(time.Hour)), healthy("i-b", 0, ago(time.Hour)))
	sc := &fakeScaler{group: group("i-a", "i-b")}
	sc.group.Min = 2
	run(t, st, sc)
	if len(sc.terminated) != 0 {
		t.Fatalf("terminated %v below the group's min", sc.terminated)
	}
}

func TestNoScaleInWhileBooting(t *testing.T) {
	st := newStore(healthy("i-a", 0, ago(time.Hour)), healthy("i-b", 0, ago(time.Hour)))
	sc := &fakeScaler{group: group("i-a", "i-b", "i-new")}
	sc.group.Instances[2].LaunchedAt = now.Add(-time.Minute)
	run(t, st, sc)
	if len(sc.terminated) != 0 {
		t.Fatalf("terminated %v while a server was booting", sc.terminated)
	}
}

func TestScaleOutCappedAtMax(t *testing.T) {
	st := newStore(healthy("i-a", 32000, 0), healthy("i-b", 32000, 0))
	sc := &fakeScaler{group: group("i-a", "i-b")}
	sc.group.Max = 2
	m := &Manager{Store: st, Scaler: sc, Config: DefaultConfig(), Now: func() time.Time { return now }}
	r, err := m.Run(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(sc.setDesired) != 0 {
		t.Fatalf("SetDesired = %v above max", sc.setDesired)
	}
	if len(r.Errors) != 1 {
		t.Errorf("want one error about the max, got %v", r.Errors)
	}
}

func TestLeftoverRowsAreDeleted(t *testing.T) {
	drained := healthy("i-drained", 0, ago(time.Hour))
	drained.Status = StatusDraining
	dead := healthy("i-dead", 0, 0)
	dead.Status, dead.HeartbeatAt = StatusDead, ago(time.Hour)
	st := newStore(drained, dead, healthy("i-a", 0, ago(time.Minute)))
	sc := &fakeScaler{group: group("i-a")} // neither instance exists any more
	run(t, st, sc)
	if len(st.servers) != 1 {
		t.Fatalf("rows left: %v, want only i-a", st.servers)
	}
	if len(sc.terminated)+len(sc.setDesired) != 0 {
		t.Errorf("changed the group: %v %v", sc.terminated, sc.setDesired)
	}
}

func TestDeadRowWithLiveInstanceIsTerminatedAgain(t *testing.T) {
	dead := healthy("i-dead", 0, 0)
	dead.Status, dead.HeartbeatAt = StatusDead, ago(time.Hour)
	st := newStore(dead, healthy("i-a", 0, ago(time.Minute)))
	sc := &fakeScaler{group: group("i-dead", "i-a")}
	run(t, st, sc)
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-dead", false}}) {
		t.Fatalf("terminated = %v", sc.terminated)
	}
}

func TestListErrorStopsTheRun(t *testing.T) {
	st := newStore()
	st.listErr = errors.New("throttled")
	sc := &fakeScaler{group: Group{Max: 6}}
	m := &Manager{Store: st, Scaler: sc, Config: DefaultConfig(), Now: func() time.Time { return now }}
	if _, err := m.Run(context.Background()); err == nil {
		t.Fatal("want an error")
	}
	if len(sc.setDesired) != 0 {
		t.Error("scaled without knowing the fleet")
	}
}
