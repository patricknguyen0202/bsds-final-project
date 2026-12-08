package game

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/ws"
)

// Phases of a game in memory (api.yaml GamePhase).
const (
	phaseLobby    = "LOBBY"
	phaseQuestion = "QUESTION"
	phaseResults  = "RESULTS"
	phaseFinished = "FINISHED"
)

// Why a game finished (api.yaml WsFinal.reason).
const (
	ReasonCompleted    = "COMPLETED"
	ReasonHostEnded    = "HOST_ENDED"
	ReasonHostTimeout  = "HOST_TIMEOUT"
	ReasonLobbyTimeout = "LOBBY_TIMEOUT"
)

var (
	pinPattern      = regexp.MustCompile(`^[0-9]{6}$`)
	usernamePattern = regexp.MustCompile(`^[A-Za-z0-9_ .-]{1,20}$`)
)

// Player is one participant of a game.
type Player struct {
	id       string
	username string
	lower    string
	token    string
	conn     *ws.Conn // nil while disconnected

	score      int
	rank       int
	answered   bool
	choice     int
	responseMs int
	lastPoints int
}

// Game is one running game. Everything below mu is guarded by it.
type Game struct {
	pin           string
	gameID        string
	quizID        string
	quizTitle     string
	questions     []Question
	maxPlayers    int
	hostTokenHash string

	// storedReserved is reservedSlots as stored in DynamoDB. It is set at
	// claim and lowered only when W4 succeeds, so W5 releases the right amount.
	storedReserved atomic.Int64
	w4Done         chan struct{} // closed when the W4 goroutine ends; nil before start

	mu            sync.Mutex
	phase         string
	reservedSlots int // in memory: maxPlayers until start, then the player count
	qIndex        int
	qStartedAt    time.Time
	qTimer        *time.Timer
	lobbyStop     chan struct{}
	host          *ws.Conn
	lastHostRes   *hostResultsMsg

	// Timers. Each has a generation number: a timer that fires after it was
	// replaced or stopped sees a newer generation and does nothing.
	hostTimer *time.Timer
	hostGen   int
	idleTimer *time.Timer
	idleGen   int

	players map[string]*Player // by lowercase username
	byToken map[string]*Player
	ranked  []*Player // players in rank order as of the last close

	connected         int // players with an open socket
	connectedAnswered int // of those, how many answered the open question
	answeredCount     int // everyone who answered the open question
	lastProgress      time.Time
}

type session struct {
	g      *Game
	player *Player // nil for the host
}

// Handler is the gameplay code behind the WebSocket layer.
type Handler struct {
	cfg      Config
	store    Store
	serverID string

	mu         sync.Mutex
	games      map[string]*Game
	claimLocks map[string]*sync.Mutex
}

// NewHandler creates the handler for the game server serverID.
func NewHandler(cfg Config, store Store, serverID string) *Handler {
	return &Handler{
		cfg: cfg, store: store, serverID: serverID,
		games: make(map[string]*Game), claimLocks: make(map[string]*sync.Mutex),
	}
}

// ActiveGames implements lifecycle.GameStats.
func (h *Handler) ActiveGames() int {
	n := 0
	for _, g := range h.snapshot() {
		g.mu.Lock()
		if g.phase != phaseFinished {
			n++
		}
		g.mu.Unlock()
	}
	return n
}

// Reserved implements lifecycle.GameStats: slots held by games still running.
func (h *Handler) Reserved() int {
	n := 0
	for _, g := range h.snapshot() {
		g.mu.Lock()
		if g.phase != phaseFinished {
			n += g.reservedSlots
		}
		g.mu.Unlock()
	}
	return n
}

func (h *Handler) snapshot() []*Game {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]*Game, 0, len(h.games))
	for _, g := range h.games {
		out = append(out, g)
	}
	return out
}

func (h *Handler) lookup(pin string) *Game {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.games[pin]
}

func (h *Handler) claimLock(pin string) *sync.Mutex {
	h.mu.Lock()
	defer h.mu.Unlock()
	m := h.claimLocks[pin]
	if m == nil {
		m = &sync.Mutex{}
		h.claimLocks[pin] = m
	}
	return m
}

// incoming holds the fields of every client message. Numbers stay raw so
// wrong types (a string or a boolean where an integer belongs) can be told apart.
type incoming struct {
	Pin        string          `json:"pin"`
	HostToken  string          `json:"hostToken"`
	Username   string          `json:"username"`
	Token      string          `json:"token"`
	QIndex     json.RawMessage `json:"qIndex"`
	Choice     json.RawMessage `json:"choice"`
	ResponseMs json.RawMessage `json:"responseMs"`
}

// OnMessage implements ws.Handler.
func (h *Handler) OnMessage(c *ws.Conn, env ws.Envelope, raw []byte) {
	var m incoming
	if err := json.Unmarshal(raw, &m); err != nil {
		reject(c, env, 400, "INVALID_MESSAGE", "malformed message", ws.ClosePolicyViolation)
		return
	}
	s, _ := c.Session().(*session)
	if s == nil {
		switch env.Type {
		case "host_claim":
			h.claim(c, env, m)
		case "join":
			h.join(c, env, m)
		case "rejoin":
			h.rejoin(c, env, m)
		default:
			reject(c, env, 400, "INVALID_MESSAGE", env.Type+" cannot be the first message", ws.ClosePolicyViolation)
		}
		return
	}
	g := s.g
	switch env.Type {
	case "start", "next", "end":
		if s.player != nil {
			_ = c.Send(ws.NewError(env, 403, "NOT_HOST", "only the host can do this"))
			return
		}
		g.mu.Lock()
		defer g.mu.Unlock()
		switch env.Type {
		case "start":
			h.start(c, env, g)
		case "next":
			h.next(c, env, g)
		default:
			h.end(c, env, g)
		}
	case "answer":
		g.mu.Lock()
		defer g.mu.Unlock()
		h.answer(c, env, g, s, m)
	default:
		_ = c.Send(ws.NewError(env, 400, "INVALID_MESSAGE", env.Type+" is not valid here"))
	}
}

// reject sends an error and, when closeCode is not 0, closes the socket.
func reject(c *ws.Conn, env ws.Envelope, status int, code, msg string, closeCode int) {
	_ = c.Send(ws.NewError(env, status, code, msg))
	if closeCode != 0 {
		c.CloseWith(closeCode, code)
	}
}

func (h *Handler) storeCtx() (context.Context, context.CancelFunc) {
	return context.WithTimeout(context.Background(), h.cfg.StoreTimeout)
}

// ---------------------------------------------------------------- host_claim

func hashToken(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}

func (h *Handler) claim(c *ws.Conn, env ws.Envelope, m incoming) {
	if !pinPattern.MatchString(m.Pin) || m.HostToken == "" {
		reject(c, env, 400, "INVALID_MESSAGE", "host_claim needs a 6-digit pin and a hostToken", ws.ClosePolicyViolation)
		return
	}
	// A second claim for the same PIN waits for the first, then takes the
	// in-memory path.
	lock := h.claimLock(m.Pin)
	lock.Lock()
	defer lock.Unlock()

	if g := h.lookup(m.Pin); g != nil {
		h.reclaim(c, env, g, m.HostToken)
		return
	}

	ctx, cancel := h.storeCtx()
	defer cancel()
	row, err := h.store.GetGame(ctx, m.Pin)
	switch {
	case errors.Is(err, ErrNotFound):
		reject(c, env, 404, "GAME_NOT_FOUND", "game "+m.Pin+" not found", ws.CloseGameNotFound)
		return
	case err != nil:
		log.Printf("game %s: read game: %v", m.Pin, err)
		reject(c, env, 500, "INTERNAL", "internal error", 1011)
		return
	}
	if row.ServerID != h.serverID {
		reject(c, env, 404, "WRONG_SERVER", "game "+m.Pin+" is on another server", ws.CloseGameNotFound)
		return
	}
	if subtle.ConstantTimeCompare([]byte(hashToken(m.HostToken)), []byte(row.HostTokenHash)) != 1 {
		reject(c, env, 401, "INVALID_TOKEN", "invalid host token", ws.CloseInvalidToken)
		return
	}
	if row.Status != StatusCreated {
		reject(c, env, 410, "GAME_FINISHED", "game "+m.Pin+" is "+row.Status, ws.CloseNormal)
		return
	}
	quiz, err := h.store.GetQuiz(ctx, row.QuizID)
	if err != nil || len(quiz.Questions) == 0 {
		log.Printf("game %s: read quiz %q: %v", m.Pin, row.QuizID, err)
		reject(c, env, 500, "INTERNAL", "internal error", 1011)
		return
	}

	g := &Game{
		pin: m.Pin, gameID: row.GameID, quizID: row.QuizID, quizTitle: quiz.Title,
		questions: quiz.Questions, maxPlayers: row.MaxPlayers, hostTokenHash: row.HostTokenHash,
		phase: phaseLobby, reservedSlots: row.ReservedSlots, qIndex: -1,
		players: make(map[string]*Player), byToken: make(map[string]*Player),
		lobbyStop: make(chan struct{}),
	}
	g.storedReserved.Store(int64(row.ReservedSlots))

	// The game is in memory before W3, so a player who sees LOBBY in
	// GET /games/{pin} always finds it here.
	h.mu.Lock()
	h.games[m.Pin] = g
	h.mu.Unlock()

	if err := h.store.Claim(ctx, m.Pin, h.serverID); err != nil {
		h.remove(g)
		if errors.Is(err, ErrConditionFailed) { // the Fleet Manager expired it first
			reject(c, env, 410, "GAME_FINISHED", "game "+m.Pin+" has expired", ws.CloseNormal)
			return
		}
		log.Printf("game %s: claim: %v", m.Pin, err)
		reject(c, env, 500, "INTERNAL", "internal error", 1011)
		return
	}

	g.mu.Lock()
	defer g.mu.Unlock()
	g.host = c
	c.SetSession(&session{g: g})
	go h.lobbyLoop(g, g.lobbyStop)
	h.armLobbyIdle(g)
	_ = c.Send(g.claimedMsg(env.ReqID))
}

// reclaim handles a host_claim for a game that is already in memory (the host
// reconnecting).
func (h *Handler) reclaim(c *ws.Conn, env ws.Envelope, g *Game, token string) {
	if subtle.ConstantTimeCompare([]byte(hashToken(token)), []byte(g.hostTokenHash)) != 1 {
		reject(c, env, 401, "INVALID_TOKEN", "invalid host token", ws.CloseInvalidToken)
		return
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.phase == phaseFinished {
		reject(c, env, 410, "GAME_FINISHED", "game "+g.pin+" is finished", ws.CloseNormal)
		return
	}
	if old := g.host; old != nil && old != c {
		old.CloseWith(ws.CloseSuperseded, "host connected from a newer socket")
	}
	g.host = c
	g.stopHostTimeout()
	if g.phase == phaseLobby {
		h.armLobbyIdle(g) // a host command counts as activity
	}
	c.SetSession(&session{g: g})
	_ = c.Send(g.claimedMsg(env.ReqID))
	switch g.phase {
	case phaseQuestion:
		_ = c.Send(g.hostQuestionMsg())
	case phaseResults:
		if g.lastHostRes != nil {
			_ = c.Send(g.lastHostRes)
		}
	}
}

func (h *Handler) remove(g *Game) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.games[g.pin] == g {
		delete(h.games, g.pin)
	}
}

// lobbyLoop sends the host the player count every LobbyTick while in LOBBY.
func (h *Handler) lobbyLoop(g *Game, stop <-chan struct{}) {
	t := time.NewTicker(h.cfg.LobbyTick)
	defer t.Stop()
	for {
		select {
		case <-stop:
			return
		case <-t.C:
		}
		g.mu.Lock()
		if g.phase == phaseLobby && g.host != nil {
			_ = g.host.Send(lobbyMsg{Type: "lobby", PlayerCount: len(g.players),
				ConnectedCount: g.connected, MaxPlayers: g.maxPlayers})
		}
		g.mu.Unlock()
	}
}

func (g *Game) stopLobby() {
	select {
	case <-g.lobbyStop:
	default:
		close(g.lobbyStop)
	}
}

// ---------------------------------------------------------------------- join

func (h *Handler) join(c *ws.Conn, env ws.Envelope, m incoming) {
	if !pinPattern.MatchString(m.Pin) {
		reject(c, env, 400, "INVALID_MESSAGE", "join needs a 6-digit pin", ws.ClosePolicyViolation)
		return
	}
	g := h.lookup(m.Pin)
	if g == nil {
		reject(c, env, 404, "GAME_NOT_FOUND", "game "+m.Pin+" not found", ws.CloseGameNotFound)
		return
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	switch {
	case g.phase == phaseFinished:
		reject(c, env, 410, "GAME_FINISHED", "game "+m.Pin+" is finished", ws.CloseNormal)
		return
	case g.phase != phaseLobby:
		reject(c, env, 409, "JOINING_CLOSED", "the game has already started", ws.CloseNormal)
		return
	case !usernamePattern.MatchString(m.Username):
		reject(c, env, 400, "INVALID_USERNAME", "username must be 1-20 characters: letters, digits, space, _ - .", ws.CloseNormal)
		return
	}
	lower := strings.ToLower(m.Username)
	if _, taken := g.players[lower]; taken {
		reject(c, env, 409, "USERNAME_TAKEN", "that username is taken", ws.CloseNormal)
		return
	}
	if len(g.players) >= g.maxPlayers {
		reject(c, env, 409, "GAME_FULL", "the game is full", ws.CloseNormal)
		return
	}
	p := &Player{id: randomHex(8), username: m.Username, lower: lower, token: randomToken(), conn: c}
	g.players[lower] = p
	g.byToken[p.token] = p
	g.connected++
	h.armLobbyIdle(g)
	c.SetSession(&session{g: g, player: p})
	_ = c.Send(joinedMsg{Type: "joined", ReqID: env.ReqID, Pin: g.pin, PlayerID: p.id, Token: p.token, Username: p.username})
}

func randomHex(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func randomToken() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	return base64.RawURLEncoding.EncodeToString(b)
}

// --------------------------------------------------- start, next, end (host)

func (h *Handler) start(c *ws.Conn, env ws.Envelope, g *Game) {
	if g.phase != phaseLobby || len(g.players) == 0 {
		_ = c.Send(ws.NewError(env, 409, "WRONG_PHASE", "start needs a lobby with at least one player"))
		return
	}
	g.stopLobby()
	g.stopLobbyIdle()
	n := len(g.players)
	g.reservedSlots = n

	// W4 runs in the background; the game never waits on DynamoDB.
	max := int(g.storedReserved.Load())
	done := make(chan struct{})
	g.w4Done = done
	go h.runStart(g, max, n, done)

	h.openQuestion(g, 0)
}

func (h *Handler) runStart(g *Game, max, n int, done chan<- struct{}) {
	defer close(done)
	var err error
	for try := 0; try < 3; try++ {
		ctx, cancel := h.storeCtx()
		err = h.store.Start(ctx, g.pin, h.serverID, max, n)
		cancel()
		if !errors.Is(err, ErrConflict) {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if err != nil {
		log.Printf("game %s: start write (W4) failed, game continues: %v", g.pin, err)
		return
	}
	g.storedReserved.Store(int64(n))
}

func (h *Handler) next(c *ws.Conn, env ws.Envelope, g *Game) {
	if g.phase != phaseResults {
		_ = c.Send(ws.NewError(env, 409, "WRONG_PHASE", "next is only valid after a question closed"))
		return
	}
	if g.qIndex+1 >= len(g.questions) {
		h.finish(g, ReasonCompleted)
		return
	}
	h.openQuestion(g, g.qIndex+1)
}

func (h *Handler) end(c *ws.Conn, env ws.Envelope, g *Game) {
	if g.phase == phaseFinished {
		_ = c.Send(ws.NewError(env, 410, "GAME_FINISHED", "the game is already finished"))
		return
	}
	h.finish(g, ReasonHostEnded)
}

// ------------------------------------------------------------- open a question

// openQuestion must be called with g.mu held.
func (h *Handler) openQuestion(g *Game, i int) {
	q := g.questions[i]
	g.phase = phaseQuestion
	g.qIndex = i
	g.qStartedAt = time.Now()
	g.lastProgress = time.Time{}
	g.answeredCount, g.connectedAnswered = 0, 0
	conns := make([]*ws.Conn, 0, g.connected)
	for _, p := range g.players {
		p.answered = false
		if p.conn != nil {
			conns = append(conns, p.conn)
		}
	}
	// Encoded once, queued for every player.
	pm, err := ws.Prepare(questionMsg{Type: "question", QIndex: i, QuestionCount: len(g.questions),
		TimeLimitMs: q.TimeLimitMs, SentAt: time.Now().UnixMilli()})
	if err != nil {
		log.Printf("game %s: prepare question: %v", g.pin, err)
	} else {
		ws.Broadcast(conns, pm)
	}
	if g.host != nil {
		_ = g.host.Send(g.hostQuestionMsg())
	}
	limit := time.Duration(q.TimeLimitMs)*time.Millisecond + h.cfg.AnswerGrace
	g.qTimer = time.AfterFunc(limit, func() {
		g.mu.Lock()
		defer g.mu.Unlock()
		h.closeQuestion(g, i, "TIMER")
	})
}

// -------------------------------------------------------------------- answer

// parseInt reads a JSON integer. Strings, booleans, null and fractions are
// rejected.
func parseInt(raw json.RawMessage) (int, bool) {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || raw[0] == '"' || raw[0] == 't' || raw[0] == 'f' || raw[0] == 'n' {
		return 0, false
	}
	n, err := strconv.ParseInt(string(raw), 10, 64)
	if err != nil || n > 1<<31 || n < -(1<<31) {
		return 0, false
	}
	return int(n), true
}

// answer runs the checks of specs/gameplay-websocket.yaml in order. The first
// failure sends an error and the socket stays open.
func (h *Handler) answer(c *ws.Conn, env ws.Envelope, g *Game, s *session, m incoming) {
	fail := func(status int, code, msg string) { _ = c.Send(ws.NewError(env, status, code, msg)) }
	p := s.player
	switch {
	case p == nil:
		fail(403, "NOT_PLAYER", "only players answer")
		return
	case g.phase != phaseQuestion:
		fail(409, "WRONG_PHASE", "no question is open")
		return
	}
	choice, ok := parseInt(m.Choice)
	if !ok || choice < 0 || choice > 3 {
		fail(400, "INVALID_CHOICE", "choice must be an integer from 0 to 3")
		return
	}
	qIndex, ok := parseInt(m.QIndex)
	if !ok {
		fail(400, "INVALID_MESSAGE", "qIndex must be an integer")
		return
	}
	if qIndex != g.qIndex {
		fail(409, "WRONG_QUESTION", "that question is not open")
		return
	}
	if p.answered {
		fail(409, "ALREADY_ANSWERED", "you already answered this question")
		return
	}
	limit := time.Duration(g.questions[g.qIndex].TimeLimitMs) * time.Millisecond
	elapsed := time.Since(g.qStartedAt)
	if elapsed > limit+h.cfg.AnswerGrace {
		fail(410, "DEADLINE_PASSED", "the question has closed")
		return
	}
	responseMs, ok := parseInt(m.ResponseMs)
	if !ok || responseMs < 0 {
		fail(422, "INVALID_RESPONSE_TIME", "responseMs must be an integer of at least 0")
		return
	}
	if h.cfg.StrictTiming && time.Duration(responseMs)*time.Millisecond > elapsed+h.cfg.ResponseSlack {
		fail(422, "INVALID_RESPONSE_TIME", "responseMs is longer than the question has been open")
		return
	}

	p.answered, p.choice, p.responseMs = true, choice, responseMs
	g.answeredCount++
	if p.conn != nil {
		g.connectedAnswered++
	}
	_ = c.Send(answerAckMsg{Type: "answer_ack", ReqID: env.ReqID, QIndex: qIndex})

	if g.host != nil && time.Since(g.lastProgress) >= h.cfg.ProgressInterval {
		g.lastProgress = time.Now()
		left := max(0, int((limit - elapsed).Milliseconds()))
		_ = g.host.Send(progressMsg{Type: "progress", QIndex: g.qIndex, Answered: g.answeredCount,
			Connected: g.connected, TimeLeftMs: left})
	}
	h.earlyFinish(g)
}

// earlyFinish closes the question when every connected player has answered.
// With nobody connected the timer closes it.
func (h *Handler) earlyFinish(g *Game) {
	if g.phase == phaseQuestion && g.connected > 0 && g.connectedAnswered == g.connected {
		h.closeQuestion(g, g.qIndex, "ALL_ANSWERED")
	}
}

// ------------------------------------------------------------ close a question

// closeQuestion must be called with g.mu held. It does nothing unless the
// question i is the open one, so the timer and the early finish can race.
func (h *Handler) closeQuestion(g *Game, i int, closedBy string) {
	if g.phase != phaseQuestion || g.qIndex != i {
		return
	}
	g.phase = phaseResults
	if g.qTimer != nil {
		g.qTimer.Stop()
	}
	q := g.questions[i]

	distribution := make([]int, 4)
	answered := 0
	for _, p := range g.players {
		p.lastPoints = 0
		if !p.answered {
			continue
		}
		distribution[p.choice]++
		answered++
		if p.choice == q.CorrectIndex {
			p.lastPoints = points(p.responseMs, q.TimeLimitMs)
			p.score += p.lastPoints
		}
	}
	g.rank()
	top5 := g.top(5)

	for _, p := range g.players {
		if p.conn == nil {
			continue
		}
		msg := resultsMsg{Type: "results", QIndex: i, CorrectIndex: q.CorrectIndex,
			Correct: p.answered && p.choice == q.CorrectIndex, Points: p.lastPoints,
			Score: p.score, Rank: p.rank, PlayerCount: len(g.players), Top5: top5}
		if p.answered {
			choice := p.choice
			msg.YourChoice = &choice
		}
		_ = p.conn.Send(msg)
	}
	g.lastHostRes = &hostResultsMsg{Type: "host_results", QIndex: i, CorrectIndex: q.CorrectIndex,
		Distribution: distribution, Answered: answered, PlayerCount: len(g.players), Top5: top5,
		IsLastQuestion: i == len(g.questions)-1, ClosedBy: closedBy}
	if g.host != nil {
		_ = g.host.Send(g.lastHostRes)
	}
}

// rank sorts the players and caches the order in g.ranked.
func (g *Game) rank() {
	list := make([]*Player, 0, len(g.players))
	for _, p := range g.players {
		list = append(list, p)
	}
	rankPlayers(list)
	g.ranked = list
}

func (g *Game) top(n int) []entry {
	n = min(n, len(g.ranked))
	out := make([]entry, n)
	for i := 0; i < n; i++ {
		p := g.ranked[i]
		out[i] = entry{Rank: p.rank, Username: p.username, Score: p.score}
	}
	return out
}

// -------------------------------------------------------------------- finish

// finish must be called with g.mu held.
func (h *Handler) finish(g *Game, reason string) {
	if g.phase == phaseFinished {
		return
	}
	g.phase = phaseFinished
	if g.qTimer != nil {
		g.qTimer.Stop()
	}
	g.stopLobby()
	g.stopLobbyIdle()
	g.stopHostTimeout()
	g.rank()

	podium, leaderboard := g.top(3), g.top(10)
	if g.host != nil {
		_ = g.host.Send(finalMsg{Type: "final", Reason: reason, Podium: podium,
			Leaderboard: leaderboard, PlayerCount: len(g.players)})
		g.host.CloseWith(ws.CloseNormal, "game finished")
	}
	for _, p := range g.players {
		if p.conn == nil {
			continue
		}
		rank, score := p.rank, p.score
		_ = p.conn.Send(finalMsg{Type: "final", Reason: reason, Podium: podium,
			Leaderboard: leaderboard, PlayerCount: len(g.players), YourRank: &rank, YourScore: &score})
		p.conn.CloseWith(ws.CloseNormal, "game finished")
	}

	in := FinishInput{
		Pin: g.pin, GameID: g.gameID, ServerID: h.serverID, PlayerCount: len(g.players),
		TTLSec: h.cfg.TerminalTTLSec,
	}
	if reason == ReasonLobbyTimeout {
		in.Terminal, in.From = StatusExpired, []string{StatusLobby}
	} else {
		in.Terminal, in.From = StatusEnded, []string{StatusLobby, StatusPlaying}
		top := min(h.cfg.ResultsTopN, len(g.ranked))
		for i := 0; i < top; i++ {
			p := g.ranked[i]
			in.Results = append(in.Results, ResultRow{Position: i + 1, Rank: p.rank, Username: p.username, Score: p.score})
		}
	}
	go h.persist(g, in, g.w4Done)
}

// persist is W5. It waits for the start write, so it knows how many slots the
// game holds, then retries with backoff. A failed condition means someone else
// (the Fleet Manager) already closed the game, which is fine.
func (h *Handler) persist(g *Game, in FinishInput, w4Done <-chan struct{}) {
	if w4Done != nil {
		<-w4Done
	}
	in.Held = int(g.storedReserved.Load())
	for attempt := 0; ; attempt++ {
		ctx, cancel := h.storeCtx()
		err := h.store.Finish(ctx, in)
		cancel()
		if err == nil {
			break
		}
		if errors.Is(err, ErrConditionFailed) {
			log.Printf("game %s: already closed elsewhere, nothing to release", g.pin)
			break
		}
		if attempt >= len(h.cfg.FinishBackoffs) {
			log.Printf("game %s: end write (W5) failed, slots stay reserved until restart: %v", g.pin, err)
			break
		}
		log.Printf("game %s: end write (W5) failed, retrying: %v", g.pin, err)
		time.Sleep(h.cfg.FinishBackoffs[attempt])
	}
	h.remove(g)
}

// ------------------------------------------------------------------ OnClose

// OnClose implements ws.Handler.
func (h *Handler) OnClose(c *ws.Conn) {
	s, _ := c.Session().(*session)
	if s == nil {
		return
	}
	g := s.g
	g.mu.Lock()
	defer g.mu.Unlock()
	if s.player == nil {
		if g.host == c {
			g.host = nil
			if g.phase != phaseFinished {
				h.armHostTimeout(g)
			}
		}
		return
	}
	p := s.player
	if p.conn != c { // superseded by a newer socket
		return
	}
	p.conn = nil
	g.connected--
	if p.answered {
		g.connectedAnswered--
	}
	h.earlyFinish(g)
}

// ------------------------------------------------------------------- rejoin

// rejoin reattaches a returning player by token and sends a snapshot, so the
// client can redraw its screen. Allowed in any phase except FINISHED.
func (h *Handler) rejoin(c *ws.Conn, env ws.Envelope, m incoming) {
	if !pinPattern.MatchString(m.Pin) || m.Token == "" {
		reject(c, env, 400, "INVALID_MESSAGE", "rejoin needs a 6-digit pin and a token", ws.ClosePolicyViolation)
		return
	}
	g := h.lookup(m.Pin)
	if g == nil {
		reject(c, env, 404, "GAME_NOT_FOUND", "game "+m.Pin+" not found", ws.CloseGameNotFound)
		return
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.phase == phaseFinished {
		reject(c, env, 410, "GAME_FINISHED", "game "+m.Pin+" is finished", ws.CloseNormal)
		return
	}
	p := g.byToken[m.Token]
	if p == nil {
		reject(c, env, 401, "INVALID_TOKEN", "unknown player token", ws.CloseInvalidToken)
		return
	}
	if old := p.conn; old != nil {
		if old != c {
			old.CloseWith(ws.CloseSuperseded, "player connected from a newer socket")
		}
	} else { // the player was disconnected, so they count as connected again
		g.connected++
		if p.answered {
			g.connectedAnswered++
		}
	}
	p.conn = c
	c.SetSession(&session{g: g, player: p})

	snap := snapshotMsg{Type: "snapshot", ReqID: env.ReqID, Pin: g.pin, Username: p.username,
		Phase: g.phase, QuestionCount: len(g.questions), Score: p.score}
	if p.rank > 0 { // ranked after the first closed question
		rank := p.rank
		snap.Rank = &rank
	}
	if g.phase == phaseQuestion || g.phase == phaseResults {
		q := g.qIndex
		snap.QIndex = &q
	}
	if g.phase == phaseQuestion {
		limit := time.Duration(g.questions[g.qIndex].TimeLimitMs) * time.Millisecond
		left := max(0, int((limit - time.Since(g.qStartedAt)).Milliseconds()))
		snap.TimeLeftMs = &left
		snap.AnsweredCurrent = p.answered
	}
	_ = c.Send(snap)
}

// ------------------------------------------------------------------- timers

// armLobbyIdle (re)starts the idle timer of a lobby. A lobby with no join and
// no host command for LobbyIdle ends with LOBBY_TIMEOUT. Call with g.mu held.
func (h *Handler) armLobbyIdle(g *Game) {
	g.stopLobbyIdle()
	if h.cfg.LobbyIdle <= 0 {
		return
	}
	gen := g.idleGen
	g.idleTimer = time.AfterFunc(h.cfg.LobbyIdle, func() {
		g.mu.Lock()
		defer g.mu.Unlock()
		if g.idleGen == gen && g.phase == phaseLobby {
			h.finish(g, ReasonLobbyTimeout)
		}
	})
}

func (g *Game) stopLobbyIdle() {
	g.idleGen++
	if g.idleTimer != nil {
		g.idleTimer.Stop()
		g.idleTimer = nil
	}
}

// armHostTimeout starts the timer for a game whose host socket closed. A
// host_claim before it fires cancels it. Call with g.mu held.
func (h *Handler) armHostTimeout(g *Game) {
	g.stopHostTimeout()
	if h.cfg.HostTimeout <= 0 {
		return
	}
	gen := g.hostGen
	g.hostTimer = time.AfterFunc(h.cfg.HostTimeout, func() {
		g.mu.Lock()
		defer g.mu.Unlock()
		if g.hostGen == gen && g.host == nil && g.phase != phaseFinished {
			h.finish(g, ReasonHostTimeout)
		}
	})
}

func (g *Game) stopHostTimeout() {
	g.hostGen++
	if g.hostTimer != nil {
		g.hostTimer.Stop()
		g.hostTimer = nil
	}
}
