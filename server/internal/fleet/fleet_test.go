package fleet

import (
	"context"
	"errors"
	"reflect"
	"sort"
	"strings"
	"testing"
	"time"
)

var now = time.Unix(1_800_000_000, 0)

func ago(d time.Duration) int64 { return now.Add(-d).Unix() }

// fakeStore applies the same conditions as DynamoStore to in-memory rows.
type fakeStore struct {
	servers map[string]*Server
	games   map[string]*Game

	beforeMarkDead func(id string) // runs between the Scan and W7a
	beforeDrain    func(id string) // runs between the Scan and W6
	beforeExpire   func(pin string)
	listErr        error
	writes         int
}

func newStore(servers ...Server) *fakeStore {
	f := &fakeStore{servers: map[string]*Server{}, games: map[string]*Game{}}
	for i := range servers {
		s := servers[i]
		f.servers[s.ID] = &s
	}
	return f
}

func (f *fakeStore) addGame(g Game) { f.games[g.Pin] = &g }

func (f *fakeStore) ListServers(context.Context) ([]Server, error) {
	if f.listErr != nil {
		return nil, f.listErr
	}
	var out []Server
	for _, s := range f.servers {
		out = append(out, *s)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out, nil
}

func (f *fakeStore) UnclaimedGames(_ context.Context, before int64) ([]Game, error) {
	var out []Game
	for _, g := range f.games {
		if g.Status == GameCreated && g.CreatedAt <= before {
			out = append(out, *g)
		}
	}
	return out, nil
}

func (f *fakeStore) GetGame(_ context.Context, pin string) (Game, bool, error) {
	if g := f.games[pin]; g != nil {
		return *g, true, nil
	}
	return Game{}, false, nil
}

func (f *fakeStore) OpenGames(_ context.Context, sid string) ([]Game, error) {
	var out []Game
	for _, g := range f.games {
		if g.ServerID == sid && (g.Status == GameCreated || g.Status == GameLobby || g.Status == GamePlaying) {
			out = append(out, *g)
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Pin < out[j].Pin })
	return out, nil
}

func (f *fakeStore) MarkDead(_ context.Context, id string, before int64) (bool, error) {
	if f.beforeMarkDead != nil {
		f.beforeMarkDead(id)
	}
	s := f.servers[id]
	if s == nil || (s.Status != StatusActive && s.Status != StatusDraining) || s.HeartbeatAt >= before {
		return false, nil
	}
	f.writes++
	s.Status = StatusDead
	return true, nil
}

func (f *fakeStore) FailGame(_ context.Context, pin, sid string, _, _ int64) (bool, error) {
	g := f.games[pin]
	if g == nil || g.ServerID != sid || (g.Status != GameCreated && g.Status != GameLobby && g.Status != GamePlaying) {
		return false, nil
	}
	f.writes++
	g.Status, g.ReservedSlots = "FAILED", 0
	return true, nil
}

func (f *fakeStore) ExpireGame(_ context.Context, want Game, _, _ int64) (bool, error) {
	if f.beforeExpire != nil {
		f.beforeExpire(want.Pin)
	}
	g := f.games[want.Pin]
	if g == nil || g.ServerID != want.ServerID || g.Status != GameCreated || g.ReservedSlots != want.ReservedSlots {
		return false, nil
	}
	s := f.servers[g.ServerID]
	if s == nil || s.Reserved < g.ReservedSlots {
		return false, errors.New("server condition failed")
	}
	f.writes++
	s.Reserved -= g.ReservedSlots
	g.Status, g.ReservedSlots = "EXPIRED", 0
	return true, nil
}

func (f *fakeStore) MarkEmpty(_ context.Context, id string, t int64) (bool, error) {
	s := f.servers[id]
	if s == nil || s.Status != StatusActive || s.Reserved != 0 || s.EmptySince != 0 {
		return false, nil
	}
	f.writes++
	s.EmptySince = t
	return true, nil
}

func (f *fakeStore) Drain(_ context.Context, id string, before int64) (bool, error) {
	if f.beforeDrain != nil {
		f.beforeDrain(id)
	}
	s := f.servers[id]
	if s == nil || s.Status != StatusActive || s.Reserved != 0 || s.EmptySince == 0 || s.EmptySince > before {
		return false, nil
	}
	f.writes++
	s.Status = StatusDraining
	return true, nil
}

func (f *fakeStore) DeleteServer(_ context.Context, id, status string) (bool, error) {
	s := f.servers[id]
	if s == nil || s.Status != status || (status == StatusDraining && s.Reserved != 0) {
		return false, nil
	}
	f.writes++
	delete(f.servers, id)
	return true, nil
}

// reserve is the Directory's W1 on the fake: ACTIVE only, removes emptySince.
func (f *fakeStore) reserve(id string, n int) {
	if s := f.servers[id]; s != nil && s.Status == StatusActive {
		s.Reserved += n
		s.EmptySince = 0
	}
}

type termination struct {
	ID        string
	Decrement bool
}

// fakeScaler is an Auto Scaling group. Terminate with decrement lowers
// desired; without it the instance just disappears.
type fakeScaler struct {
	group       Group
	launched    map[string]time.Time
	launchCalls [][]string
	setDesired  []int
	terminated  []termination
}

func (f *fakeScaler) Describe(context.Context) (Group, error) {
	g := f.group
	g.Instances = append([]Instance(nil), f.group.Instances...)
	return g, nil
}

func (f *fakeScaler) LaunchTimes(_ context.Context, ids []string) (map[string]time.Time, error) {
	f.launchCalls = append(f.launchCalls, ids)
	out := map[string]time.Time{}
	for _, id := range ids {
		if t, ok := f.launched[id]; ok {
			out[id] = t
		} else {
			out[id] = now.Add(-time.Hour)
		}
	}
	return out, nil
}

func (f *fakeScaler) SetDesired(_ context.Context, n int) error {
	f.setDesired = append(f.setDesired, n)
	f.group.Desired = n
	return nil
}

func (f *fakeScaler) Terminate(_ context.Context, id string, decrement bool) error {
	f.terminated = append(f.terminated, termination{id, decrement})
	for i, in := range f.group.Instances {
		if in.ID == id {
			f.group.Instances = append(f.group.Instances[:i], f.group.Instances[i+1:]...)
			break
		}
	}
	if decrement {
		f.group.Desired--
	}
	return nil
}

// group returns an ASG named quiz-game-servers with the given InService
// instances, desired = len(ids), min 1, max 6.
func group(ids ...string) Group {
	g := Group{Name: "quiz-game-servers", Desired: len(ids), Min: 1, Max: 6}
	for _, id := range ids {
		g.Instances = append(g.Instances, Instance{ID: id, State: "InService"})
	}
	return g
}

// active is an ACTIVE server with a fresh heartbeat.
func active(id string, reserved int, emptySince int64) Server {
	return Server{ID: id, Status: StatusActive, Capacity: 32000, Reserved: reserved, HeartbeatAt: ago(5 * time.Second), EmptySince: emptySince}
}

func manager(st *fakeStore, sc *fakeScaler) *Manager {
	return &Manager{Store: st, Scaler: sc, Config: DefaultConfig(), Now: func() time.Time { return now }}
}

func run(t *testing.T, st *fakeStore, sc *fakeScaler) RunSummary {
	t.Helper()
	sum, err := manager(st, sc).Run(context.Background(), Invocation{Trigger: TriggerScheduled})
	if err != nil {
		t.Fatal(err)
	}
	if len(sum.Errors) > 0 {
		t.Fatalf("errors: %+v", sum.Errors)
	}
	return sum
}

// actions renders the run's actions as "TYPE target" for comparison.
func actions(sum RunSummary) []string {
	out := []string{}
	for _, a := range sum.Actions {
		out = append(out, a.Type+" "+a.Target)
	}
	return out
}

func wantActions(t *testing.T, sum RunSummary, want ...string) {
	t.Helper()
	if want == nil {
		want = []string{}
	}
	if got := actions(sum); !reflect.DeepEqual(got, want) {
		t.Fatalf("actions = %q\nwant      %q", got, want)
	}
}

// ── Acceptance tests from specs/fleet-manager.yaml ──

func TestAcceptOneEmptyServerSteadyState(t *testing.T) {
	st, sc := newStore(active("i-a", 0, 0)), &fakeScaler{group: group("i-a")}
	wantActions(t, run(t, st, sc), "SET_EMPTY_SINCE i-a")
	wantActions(t, run(t, st, sc)) // second run: nothing
}

func TestAcceptBusyServerScalesOut(t *testing.T) {
	st, sc := newStore(active("i-a", 30000, 0)), &fakeScaler{group: group("i-a")}
	sum := run(t, st, sc)
	wantActions(t, sum, "SCALE_OUT quiz-game-servers")
	if sum.Actions[0].Detail != "desired 1 -> 2" || sum.DesiredAfter != 2 {
		t.Errorf("detail %q, desiredAfter %d", sum.Actions[0].Detail, sum.DesiredAfter)
	}
}

func TestAcceptBootingInstanceCountsAsPending(t *testing.T) {
	st := newStore(active("i-a", 30000, 0))
	sc := &fakeScaler{group: group("i-a", "i-new"), launched: map[string]time.Time{"i-new": now.Add(-time.Minute)}}
	sum := run(t, st, sc)
	wantActions(t, sum)
	if sum.Fleet.Pending != 1 {
		t.Errorf("pending = %d, want 1", sum.Fleet.Pending)
	}
	if !reflect.DeepEqual(sc.launchCalls, [][]string{{"i-new"}}) {
		t.Errorf("LaunchTimes calls = %v, want only the instance without a row", sc.launchCalls)
	}
}

func TestAcceptNoScaleOutBeyondMax(t *testing.T) {
	ids := []string{"i-1", "i-2", "i-3", "i-4", "i-5", "i-6"}
	var servers []Server
	for _, id := range ids {
		servers = append(servers, active(id, 32000, 0))
	}
	st, sc := newStore(servers...), &fakeScaler{group: group(ids...)}
	sum := run(t, st, sc)
	wantActions(t, sum)
	if len(sum.Warnings) != 1 || !strings.Contains(sum.Warnings[0], "cap") {
		t.Errorf("warnings = %v, want one about the cap", sum.Warnings)
	}
}

func TestAcceptThreeEmptyServersScaleInOnePerRun(t *testing.T) {
	st := newStore(
		active("i-a", 0, ago(17*time.Minute)),
		active("i-b", 0, ago(16*time.Minute)),
		active("i-c", 0, ago(15*time.Minute)),
	)
	sc := &fakeScaler{group: group("i-a", "i-b", "i-c")}

	sum := run(t, st, sc)
	wantActions(t, sum, "DRAIN i-a", "TERMINATE_DRAINED i-a", "DELETE_ROW i-a")
	if sum.DesiredAfter != 2 || sc.group.Desired != 2 {
		t.Fatalf("desired = %d / %d, want 2", sum.DesiredAfter, sc.group.Desired)
	}
	wantActions(t, run(t, st, sc), "DRAIN i-b", "TERMINATE_DRAINED i-b", "DELETE_ROW i-b")
	wantActions(t, run(t, st, sc))
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-a", true}, {"i-b", true}}) {
		t.Errorf("terminated = %v", sc.terminated)
	}
}

func TestAcceptOnlyLongEmptyServerDrained(t *testing.T) {
	st := newStore(active("i-old", 0, ago(15*time.Minute)), active("i-new", 0, ago(2*time.Minute)))
	sc := &fakeScaler{group: group("i-old", "i-new")}
	wantActions(t, run(t, st, sc), "DRAIN i-old", "TERMINATE_DRAINED i-old", "DELETE_ROW i-old")
	// i-new is now the only spare (K=1): it stays, however long it is empty.
	now := now.Add(time.Hour)
	st.servers["i-new"].HeartbeatAt = now.Unix()
	m := manager(st, sc)
	m.Now = func() time.Time { return now }
	sum, _ := m.Run(context.Background(), Invocation{})
	wantActions(t, sum)
}

func TestAcceptDrainLosesToDirectoryReserve(t *testing.T) {
	st := newStore(active("i-a", 0, ago(time.Hour)), active("i-b", 0, ago(30*time.Minute)))
	st.beforeDrain = func(id string) {
		if id == "i-a" {
			st.reserve("i-a", 1000) // W1 lands first
		}
	}
	sc := &fakeScaler{group: group("i-a", "i-b")}
	sum := run(t, st, sc)
	// i-a is skipped; i-b (the next candidate) is drained instead.
	wantActions(t, sum, "DRAIN i-b", "TERMINATE_DRAINED i-b", "DELETE_ROW i-b")
	if st.servers["i-a"].Status != StatusActive || st.servers["i-a"].Reserved != 1000 {
		t.Errorf("i-a = %+v", *st.servers["i-a"])
	}
}

func TestAcceptDeadServerFailsGamesAndIsReplaced(t *testing.T) {
	dead := active("i-dead", 700, 0)
	dead.HeartbeatAt = ago(45 * time.Second)
	st := newStore(dead, active("i-a", 0, ago(time.Minute)))
	st.addGame(Game{Pin: "100001", ServerID: "i-dead", Status: GameLobby, ReservedSlots: 500})
	st.addGame(Game{Pin: "100002", ServerID: "i-dead", Status: GamePlaying, ReservedSlots: 200})
	st.addGame(Game{Pin: "100003", ServerID: "i-dead", Status: "ENDED"})
	sc := &fakeScaler{group: group("i-dead", "i-a")}

	sum := run(t, st, sc)
	wantActions(t, sum, "MARK_DEAD i-dead", "TERMINATE_DEAD i-dead", "FAIL_GAME 100001", "FAIL_GAME 100002")
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-dead", false}}) {
		t.Errorf("terminated = %v, want no decrement", sc.terminated)
	}
	if st.games["100003"].Status != "ENDED" {
		t.Error("touched an ended game")
	}
	// i-a is spare and the replacement is pending: no scale out, no scale in.
	if sum.Fleet.Pending != 1 || sum.Fleet.Dead != 1 || sum.DesiredAfter != 2 {
		t.Errorf("fleet = %+v, desiredAfter %d", sum.Fleet, sum.DesiredAfter)
	}
}

func TestAcceptHeartbeatRaceKeepsServer(t *testing.T) {
	s := active("i-a", 100, 0)
	s.HeartbeatAt = ago(time.Minute)
	st := newStore(s)
	st.beforeMarkDead = func(id string) { st.servers[id].HeartbeatAt = now.Unix() }
	sc := &fakeScaler{group: group("i-a")}
	sum := run(t, st, sc)
	for _, a := range sum.Actions {
		if a.Type == ActMarkDead || a.Type == ActTerminateDead {
			t.Fatalf("acted on a live server: %v", actions(sum))
		}
	}
}

func TestAcceptUnclaimedGameExpires(t *testing.T) {
	st := newStore(active("i-a", 500, 0), active("i-spare", 0, ago(time.Minute)))
	st.addGame(Game{Pin: "200001", ServerID: "i-a", Status: GameCreated, ReservedSlots: 500, CreatedAt: ago(11 * time.Minute)})
	st.addGame(Game{Pin: "200002", ServerID: "i-a", Status: GameCreated, ReservedSlots: 0, CreatedAt: ago(time.Minute)})
	sc := &fakeScaler{group: group("i-a", "i-spare")}

	sum := run(t, st, sc)
	if sum.Count(ActExpireGame) != 1 || sum.Actions[0].Target != "200001" {
		t.Fatalf("actions = %v", actions(sum))
	}
	if g := st.games["200001"]; g.Status != "EXPIRED" || g.ReservedSlots != 0 {
		t.Errorf("game = %+v", *g)
	}
	if st.servers["i-a"].Reserved != 0 {
		t.Errorf("server reserved = %d, want 0", st.servers["i-a"].Reserved)
	}
	// The released server is empty now, in the same run.
	if sum.Fleet.ActiveEmpty != 2 || st.servers["i-a"].EmptySince != now.Unix() {
		t.Errorf("fleet = %+v, emptySince %d", sum.Fleet, st.servers["i-a"].EmptySince)
	}
}

func TestAcceptHostClaimsBeforeExpire(t *testing.T) {
	st := newStore(active("i-a", 500, 0), active("i-spare", 0, ago(time.Minute)))
	st.addGame(Game{Pin: "200001", ServerID: "i-a", Status: GameCreated, ReservedSlots: 500, CreatedAt: ago(11 * time.Minute)})
	st.beforeExpire = func(pin string) { st.games[pin].Status = GameLobby } // W3 lands first
	sc := &fakeScaler{group: group("i-a", "i-spare")}
	sum := run(t, st, sc)
	if sum.Count(ActExpireGame) != 0 || st.games["200001"].Status != GameLobby || st.servers["i-a"].Reserved != 500 {
		t.Fatalf("actions %v, game %+v, reserved %d", actions(sum), *st.games["200001"], st.servers["i-a"].Reserved)
	}
}

func TestAcceptStuckInstanceTerminated(t *testing.T) {
	st := newStore(active("i-a", 0, ago(time.Minute)))
	sc := &fakeScaler{group: group("i-a", "i-stuck"), launched: map[string]time.Time{"i-stuck": now.Add(-12 * time.Minute)}}
	sum := run(t, st, sc)
	wantActions(t, sum, "TERMINATE_STUCK i-stuck")
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-stuck", false}}) || sum.Fleet.Stuck != 1 {
		t.Errorf("terminated %v, fleet %+v", sc.terminated, sum.Fleet)
	}
}

func TestAcceptConcurrentRunsMatchOneRun(t *testing.T) {
	// Two runs that read the same state before either writes: the second's
	// writes all fail their conditions, so the end state is one run's.
	build := func() (*fakeStore, *fakeScaler) {
		dead := active("i-dead", 300, 0)
		dead.HeartbeatAt = ago(time.Minute)
		st := newStore(dead, active("i-a", 1000, 0), active("i-b", 0, ago(time.Hour)), active("i-c", 0, ago(time.Hour)))
		st.addGame(Game{Pin: "1", ServerID: "i-dead", Status: GamePlaying, ReservedSlots: 300})
		st.addGame(Game{Pin: "2", ServerID: "i-a", Status: GameCreated, ReservedSlots: 1000, CreatedAt: ago(time.Hour)})
		return st, &fakeScaler{group: group("i-dead", "i-a", "i-b", "i-c")}
	}
	once, onceSc := build()
	run(t, once, onceSc)

	twice, sc := build()
	snapshot, _ := twice.ListServers(context.Background())
	first := manager(twice, sc)
	if _, err := first.Run(context.Background(), Invocation{}); err != nil {
		t.Fatal(err)
	}
	// The second run sees the old Scan but the current rows.
	stale := &staleList{fakeStore: twice, rows: snapshot}
	sum, err := manager(nil, sc).withStore(stale).Run(context.Background(), Invocation{})
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(serversOf(twice), serversOf(once)) || !reflect.DeepEqual(gamesOf(twice), gamesOf(once)) {
		t.Fatalf("state after two runs differs from one run\n two: %v %v\n one: %v %v",
			serversOf(twice), gamesOf(twice), serversOf(once), gamesOf(once))
	}
	for _, a := range sum.Actions {
		if a.Type != ActTerminateDead && a.Type != ActTerminateDrained && a.Type != ActScaleOut {
			t.Errorf("second run applied a DynamoDB write: %+v", a)
		}
	}
}

// staleList serves an old Scan result; every other call hits the real rows.
type staleList struct {
	*fakeStore
	rows []Server
}

func (s *staleList) ListServers(context.Context) ([]Server, error) { return s.rows, nil }

func (m *Manager) withStore(s Store) *Manager { m.Store = s; return m }

func serversOf(f *fakeStore) map[string]Server {
	out := map[string]Server{}
	for id, s := range f.servers {
		out[id] = *s
	}
	return out
}

func gamesOf(f *fakeStore) map[string]Game {
	out := map[string]Game{}
	for pin, g := range f.games {
		out[pin] = *g
	}
	return out
}

// ── Beyond the acceptance list ──

func TestEmptyFleetScalesOutFromZero(t *testing.T) {
	st, sc := newStore(), &fakeScaler{group: Group{Name: "quiz-game-servers", Max: 6}}
	sum := run(t, st, sc)
	wantActions(t, sum, "SCALE_OUT quiz-game-servers")
	if sum.DesiredAfter != 1 {
		t.Errorf("desiredAfter = %d", sum.DesiredAfter)
	}
}

func TestLaunchNotStartedCountsAsPending(t *testing.T) {
	st, sc := newStore(active("i-a", 30000, 0)), &fakeScaler{group: group("i-a")}
	sc.group.Desired = 2 // the group has not created the instance yet
	wantActions(t, run(t, st, sc))
}

func TestStaleServerIsDeadAfter30s(t *testing.T) {
	s := active("i-a", 0, ago(time.Hour))
	s.HeartbeatAt = ago(31 * time.Second)
	st, sc := newStore(s), &fakeScaler{group: group("i-a")}
	sum := run(t, st, sc)
	wantActions(t, sum, "MARK_DEAD i-a", "TERMINATE_DEAD i-a")
}

func TestTerminatingInstancesAreIgnored(t *testing.T) {
	st := newStore(active("i-a", 0, ago(time.Minute)))
	sc := &fakeScaler{group: group("i-a")}
	sc.group.Instances = append(sc.group.Instances, Instance{ID: "i-going", State: "Terminating:Wait"})
	sum := run(t, st, sc)
	wantActions(t, sum)
	if len(sc.launchCalls) != 0 {
		t.Errorf("asked for launch times of a terminating instance: %v", sc.launchCalls)
	}
}

func TestExpiryOnDeadServerIsLeftToStep1(t *testing.T) {
	dead := active("i-dead", 500, 0)
	dead.HeartbeatAt = ago(time.Hour)
	st := newStore(dead, active("i-a", 0, ago(time.Minute)))
	st.addGame(Game{Pin: "300001", ServerID: "i-dead", Status: GameCreated, ReservedSlots: 500, CreatedAt: ago(time.Hour)})
	sc := &fakeScaler{group: group("i-dead", "i-a")}
	sum := run(t, st, sc)
	if st.games["300001"].Status != "FAILED" || sum.Count(ActExpireGame) != 0 {
		t.Fatalf("game = %+v, actions %v", *st.games["300001"], actions(sum))
	}
}

func TestCleanupDeletesLeftoverRows(t *testing.T) {
	drained := active("i-drained", 0, ago(time.Hour))
	drained.Status = StatusDraining
	dead := active("i-dead", 0, 0)
	dead.Status, dead.HeartbeatAt = StatusDead, ago(time.Hour)
	st := newStore(drained, dead, active("i-a", 0, ago(time.Minute)))
	sc := &fakeScaler{group: group("i-a")} // neither instance exists any more
	sum := run(t, st, sc)
	wantActions(t, sum, "DELETE_ROW i-dead", "DELETE_ROW i-drained")
	if len(st.servers) != 1 {
		t.Errorf("rows left: %v", serversOf(st))
	}
}

func TestCleanupTerminatesHalfDrainedInstance(t *testing.T) {
	drained := active("i-drained", 0, ago(time.Hour))
	drained.Status = StatusDraining // a run stopped after W6
	st := newStore(drained, active("i-a", 0, ago(time.Minute)))
	sc := &fakeScaler{group: group("i-drained", "i-a")}
	sum := run(t, st, sc)
	wantActions(t, sum, "TERMINATE_DRAINED i-drained")
	if !reflect.DeepEqual(sc.terminated, []termination{{"i-drained", true}}) || sum.DesiredAfter != 1 {
		t.Errorf("terminated %v, desiredAfter %d", sc.terminated, sum.DesiredAfter)
	}
}

func TestRowOutsideGroupIsLeftAlone(t *testing.T) {
	st := newStore(active("i-a", 0, ago(time.Minute)), active("local-laptop", 0, ago(time.Hour)))
	sc := &fakeScaler{group: group("i-a")}
	sum := run(t, st, sc)
	for _, term := range sc.terminated {
		if term.ID == "local-laptop" {
			t.Fatal("passed a non-group row to Auto Scaling")
		}
	}
	if len(sum.Warnings) != 1 {
		t.Errorf("warnings = %v", sum.Warnings)
	}
}

func TestDryRunMakesNoWrites(t *testing.T) {
	dead := active("i-dead", 0, 0)
	dead.HeartbeatAt = ago(time.Hour)
	st := newStore(dead, active("i-a", 30000, 0))
	st.addGame(Game{Pin: "1", ServerID: "i-dead", Status: GameLobby})
	sc := &fakeScaler{group: group("i-dead", "i-a")}
	yes := true
	sum, err := manager(st, sc).Run(context.Background(), Invocation{Trigger: TriggerManual, DryRun: &yes})
	if err != nil {
		t.Fatal(err)
	}
	if st.writes != 0 || len(sc.terminated)+len(sc.setDesired) != 0 {
		t.Fatalf("dry run wrote: %d writes, %v, %v", st.writes, sc.terminated, sc.setDesired)
	}
	if !sum.DryRun || len(sum.Actions) == 0 {
		t.Fatalf("summary = %+v", sum)
	}
	for _, a := range sum.Actions {
		if !a.DryRun {
			t.Errorf("action without dryRun: %+v", a)
		}
	}
	wantActions(t, sum, "MARK_DEAD i-dead", "TERMINATE_DEAD i-dead", "FAIL_GAME 1")
}

func TestDryRunFromConfigAndManualOverride(t *testing.T) {
	st, sc := newStore(active("i-a", 30000, 0)), &fakeScaler{group: group("i-a")}
	m := manager(st, sc)
	m.Config.DryRun = true
	sum, _ := m.Run(context.Background(), Invocation{Trigger: TriggerScheduled})
	if !sum.DryRun || len(sc.setDesired) != 0 {
		t.Fatalf("DRY_RUN=true still scaled: %v", sc.setDesired)
	}
	no := false
	sum, _ = m.Run(context.Background(), Invocation{Trigger: TriggerManual, DryRun: &no})
	if sum.DryRun || len(sc.setDesired) != 1 {
		t.Fatalf("manual dryRun=false did not override: %v", sc.setDesired)
	}
}

func TestSummaryFields(t *testing.T) {
	st, sc := newStore(active("i-a", 0, ago(time.Minute)), active("i-b", 10, 0)), &fakeScaler{group: group("i-a", "i-b")}
	sum, err := manager(st, sc).Run(context.Background(), Invocation{Trigger: TriggerDirectory, Reason: "SPARE_USED"})
	if err != nil {
		t.Fatal(err)
	}
	if sum.RunAt != now.Unix() || sum.Trigger != "directory" || sum.Reason == nil || *sum.Reason != "SPARE_USED" {
		t.Errorf("summary header = %+v", sum)
	}
	want := FleetCounts{ActiveEmpty: 1, ActiveBusy: 1}
	if sum.Fleet != want {
		t.Errorf("fleet = %+v, want %+v", sum.Fleet, want)
	}
	if sum.Actions == nil || sum.Errors == nil {
		t.Error("actions and errors must be arrays, not null")
	}
}

func TestReadErrorFailsTheRun(t *testing.T) {
	st := newStore()
	st.listErr = errors.New("throttled")
	sc := &fakeScaler{group: Group{Max: 6}}
	if _, err := manager(st, sc).Run(context.Background(), Invocation{}); err == nil {
		t.Fatal("want an error")
	}
	if len(sc.setDesired) != 0 {
		t.Error("scaled without knowing the fleet")
	}
}
