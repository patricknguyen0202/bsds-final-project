// Package stub is a throwaway Handler for testing the connection layer before
// the real gameplay exists. It is NOT the game: there is no quiz, no timer and
// no scoring. Any PIN works and no database is used.
//
// It does just enough for connection tests and the capacity test:
//   - host_claim -> claimed      (a second host socket closes the first with 4009)
//   - join       -> joined       (with a random token)
//   - rejoin     -> snapshot     (an older socket for that token closes with 4009)
//   - start/next -> question broadcast to every player of the PIN + host_question
//   - answer     -> answer_ack
//
// Replace it with the gameplay Handler (Camille) in cmd/gameserver/main.go.
package stub

import (
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"log"
	"sync"
	"time"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/ws"
)

type room struct {
	host    *ws.Conn
	players map[*ws.Conn]*player
	byToken map[string]*player
	qIndex  int
}

type player struct {
	username string
	token    string
	conn     *ws.Conn
}

type session struct {
	pin    string
	isHost bool
	player *player
}

// Handler keeps rooms in memory, keyed by PIN.
type Handler struct {
	mu    sync.Mutex
	rooms map[string]*room
}

func New() *Handler { return &Handler{rooms: make(map[string]*room)} }

func (h *Handler) roomFor(pin string) *room {
	r := h.rooms[pin]
	if r == nil {
		r = &room{players: map[*ws.Conn]*player{}, byToken: map[string]*player{}}
		h.rooms[pin] = r
	}
	return r
}

// ActiveGames and Reserved implement lifecycle.GameStats.
func (h *Handler) ActiveGames() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.rooms)
}

func (h *Handler) Reserved() int { return 0 }

type incoming struct {
	Pin      string `json:"pin"`
	Username string `json:"username"`
	Token    string `json:"token"`
	QIndex   int    `json:"qIndex"`
}

func (h *Handler) OnMessage(c *ws.Conn, env ws.Envelope, raw []byte) {
	var m incoming
	_ = json.Unmarshal(raw, &m)
	s, _ := c.Session().(*session)

	switch env.Type {
	case "host_claim":
		h.mu.Lock()
		r := h.roomFor(m.Pin)
		old := r.host
		r.host = c
		count := len(r.players)
		h.mu.Unlock()
		if old != nil && old != c {
			old.CloseWith(ws.CloseSuperseded, "host connected from a newer socket")
		}
		c.SetSession(&session{pin: m.Pin, isHost: true})
		_ = c.Send(map[string]any{"type": "claimed", "reqId": env.ReqID, "pin": m.Pin,
			"gameId": "stub", "quizTitle": "stub", "questionCount": 1 << 30, "maxPlayers": 30000,
			"phase": "LOBBY", "qIndex": nil, "playerCount": count})

	case "join":
		p := &player{username: m.Username, token: newToken(), conn: c}
		h.mu.Lock()
		r := h.roomFor(m.Pin)
		r.players[c] = p
		r.byToken[p.token] = p
		h.mu.Unlock()
		c.SetSession(&session{pin: m.Pin, player: p})
		_ = c.Send(map[string]any{"type": "joined", "reqId": env.ReqID, "pin": m.Pin,
			"playerId": p.token[:8], "token": p.token, "username": p.username})

	case "rejoin":
		h.mu.Lock()
		r := h.roomFor(m.Pin)
		p := r.byToken[m.Token]
		var old *ws.Conn
		if p != nil {
			old = p.conn
			delete(r.players, old)
			p.conn = c
			r.players[c] = p
		}
		h.mu.Unlock()
		if p == nil {
			_ = c.Send(ws.NewError(env, 401, "INVALID_TOKEN", "unknown token"))
			c.CloseWith(ws.CloseInvalidToken, "invalid token")
			return
		}
		if old != nil && old != c {
			old.CloseWith(ws.CloseSuperseded, "player connected from a newer socket")
		}
		c.SetSession(&session{pin: m.Pin, player: p})
		_ = c.Send(map[string]any{"type": "snapshot", "reqId": env.ReqID, "pin": m.Pin,
			"username": p.username, "phase": "LOBBY", "questionCount": 1 << 30, "qIndex": nil,
			"timeLeftMs": nil, "answeredCurrent": false, "score": 0, "rank": nil})

	case "start", "next":
		if s == nil || !s.isHost {
			_ = c.Send(ws.NewError(env, 403, "NOT_HOST", "only the host can do this"))
			return
		}
		h.broadcastQuestion(c, s.pin)

	case "answer":
		if s == nil || s.isHost {
			_ = c.Send(ws.NewError(env, 403, "NOT_PLAYER", "only players answer"))
			return
		}
		_ = c.Send(map[string]any{"type": "answer_ack", "reqId": env.ReqID, "qIndex": m.QIndex})

	default:
		_ = c.Send(ws.NewError(env, 400, "INVALID_MESSAGE", "unknown message type"))
	}
}

func (h *Handler) broadcastQuestion(host *ws.Conn, pin string) {
	h.mu.Lock()
	r := h.roomFor(pin)
	q := r.qIndex
	r.qIndex++
	conns := make([]*ws.Conn, 0, len(r.players))
	for c := range r.players {
		conns = append(conns, c)
	}
	h.mu.Unlock()

	sentAt := time.Now().UnixMilli()
	pm, err := ws.Prepare(map[string]any{"type": "question", "qIndex": q, "questionCount": 1 << 30,
		"timeLimitMs": 20000, "sentAt": sentAt})
	if err != nil {
		log.Printf("stub: prepare question: %v", err)
		return
	}
	start := time.Now()
	queued, dropped := ws.Broadcast(conns, pm)
	log.Printf("stub: pin %s question %d queued to %d sockets in %s (%d dropped)",
		pin, q, queued, time.Since(start), dropped)

	_ = host.Send(map[string]any{"type": "host_question", "qIndex": q, "questionCount": 1 << 30,
		"timeLimitMs": 20000, "text": "stub question", "options": []string{"A", "B", "C", "D"},
		"sentAt": sentAt, "queued": queued})
}

func (h *Handler) OnClose(c *ws.Conn) {
	s, _ := c.Session().(*session)
	if s == nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	r := h.rooms[s.pin]
	if r == nil {
		return
	}
	if s.isHost && r.host == c {
		r.host = nil
	}
	delete(r.players, c) // the token stays in byToken so the player can rejoin
	if r.host == nil && len(r.players) == 0 {
		delete(h.rooms, s.pin)
	}
}

func newToken() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	return base64.RawURLEncoding.EncodeToString(b)
}
