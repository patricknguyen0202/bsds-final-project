package directory

import (
	"cmp"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"log"
	"math/big"
	mrand "math/rand/v2"
	"net/http"
	"slices"
	"strings"
	"time"

	"github.com/aws/aws-lambda-go/events"
	"github.com/google/uuid"
)

// NewPin draws a 6-digit PIN from crypto/rand. Leading zeros are kept
// (x-conventions.pin).
func NewPin() string {
	n, err := rand.Int(rand.Reader, big.NewInt(1_000_000))
	if err != nil {
		panic(err) // crypto/rand does not fail on supported platforms
	}
	return fmt.Sprintf("%06d", n)
}

// createGame serves POST /games (spec createGame steps 1-9). The retry rules
// follow step 7: a PIN collision draws a new PIN on the same server, at most
// 5 times; a transaction conflict retries the same write after 25-100 ms, at
// most 3 times; a rejected server, or a fourth conflict, moves to the next
// candidate. After the last candidate the servers are scanned once more.
func (h *Handler) createGame(ctx context.Context, in input, l *logLine) events.APIGatewayV2HTTPResponse {
	ok, err := h.Store.QuizExists(ctx, in.quizID)
	if err != nil {
		return internalError(l, err)
	}
	if !ok {
		return fail(l, http.StatusNotFound, apiError{Code: codeNotFound, Message: "Quiz " + in.quizID + " not found"})
	}

	now := h.Now().Unix()
	cutoff := now - int64(h.Config.HeartbeatFreshSec)
	n := in.maxPlayers
	// hostToken is 16 random bytes; only the hex SHA-256 of the token string is stored.
	b := make([]byte, 16)
	_, _ = rand.Read(b) // never fails since Go 1.24
	token := base64.RawURLEncoding.EncodeToString(b)
	hash := sha256.Sum256([]byte(token))
	g := Game{
		GameID: uuid.NewString(), QuizID: in.quizID, Status: statusCreated,
		MaxPlayers: n, ReservedSlots: n, HostTokenHash: hex.EncodeToString(hash[:]), CreatedAt: now,
	}
	fresh := func(s Server) bool { return s.Status == statusActive && s.HeartbeatAt >= cutoff }

	for pass := 0; pass < 2; pass++ {
		servers, err := h.Store.ScanServers(ctx)
		if err != nil {
			return internalError(l, err)
		}
		// Best fit: the fewest free slots that still hold n, then serverId.
		var candidates []Server
		for _, s := range servers {
			if fresh(s) && s.Capacity-s.Reserved >= n {
				candidates = append(candidates, s)
			}
		}
		slices.SortFunc(candidates, func(a, b Server) int {
			return cmp.Or(cmp.Compare(a.Capacity-a.Reserved, b.Capacity-b.Reserved), strings.Compare(a.ServerID, b.ServerID))
		})
		candidates = h.reorder(candidates) // test-only strategies; best_fit keeps the order above
		if len(candidates) == 0 {
			break
		}

	nextServer:
		for _, s := range candidates {
			g.Pin, g.ServerID, g.WsURL = h.NewPin(), s.ServerID, s.Address+"/ws"
			for conflicts, collisions := 0, 0; ; {
				l.Attempts++
				err := h.Store.CreateGame(ctx, s, g, cutoff)
				switch {
				case err == nil:
					l.Pin, l.ServerID = &g.Pin, &s.ServerID
					h.mu.Lock()
					h.lastServer = s.ServerID
					h.mu.Unlock()
					// This used the spare if s was empty and no other fresh server is.
					if s.Reserved == 0 && !slices.ContainsFunc(servers, func(o Server) bool {
						return o.ServerID != s.ServerID && fresh(o) && o.Reserved == 0
					}) {
						h.notify(ctx, "SPARE_USED", &g.Pin)
					}
					return respond(http.StatusCreated, struct {
						Pin        string `json:"pin"`
						GameID     string `json:"gameId"`
						WsURL      string `json:"wsUrl"`
						HostToken  string `json:"hostToken"`
						QuizID     string `json:"quizId"`
						MaxPlayers int    `json:"maxPlayers"`
						Status     string `json:"status"`
						ClaimBy    string `json:"claimBy"`
					}{
						g.Pin, g.GameID, g.WsURL, token, g.QuizID, n, g.Status,
						time.Unix(now+int64(h.Config.ClaimTimeoutSec), 0).UTC().Format(time.RFC3339),
					}, map[string]string{"Location": "/games/" + g.Pin})
				case errors.Is(err, ErrPinTaken):
					if collisions++; collisions == 5 {
						return internalError(l, fmt.Errorf("%d PIN collisions in a row on server %s", collisions, s.ServerID))
					}
					g.Pin = h.NewPin()
				case errors.Is(err, ErrTxConflict):
					if conflicts++; conflicts > 3 {
						continue nextServer
					}
					h.Sleep(time.Duration(25+mrand.IntN(76)) * time.Millisecond)
				case errors.Is(err, ErrServerRejected):
					continue nextServer
				default:
					return internalError(l, err)
				}
			}
		}
	}

	h.notify(ctx, "NO_CAPACITY", nil)
	return fail(l, http.StatusServiceUnavailable, apiError{
		Code:          codeNoCapacity,
		Message:       fmt.Sprintf("No game server has %d free slots. Capacity is starting; retry shortly.", n),
		RetryAfterSec: h.Config.NoCapacityRetryAfterSec,
	})
}

// reorder applies the test-only placement strategies (Config.PlacementStrategy) to the
// candidates, which arrive in best-fit order. best_fit (the default) keeps that order.
//   - worst_fit: the most free slots first, then serverId;
//   - round_robin: by serverId, starting after the server of the last game created
//     (wrapping around).
func (h *Handler) reorder(candidates []Server) []Server {
	switch h.Config.PlacementStrategy {
	case placeWorstFit:
		slices.SortFunc(candidates, func(a, b Server) int {
			return cmp.Or(cmp.Compare(b.Capacity-b.Reserved, a.Capacity-a.Reserved), strings.Compare(a.ServerID, b.ServerID))
		})
	case placeRoundRobin:
		slices.SortFunc(candidates, func(a, b Server) int { return strings.Compare(a.ServerID, b.ServerID) })
		h.mu.Lock()
		last := h.lastServer
		h.mu.Unlock()
		if i := slices.IndexFunc(candidates, func(s Server) bool { return s.ServerID > last }); i > 0 {
			candidates = append(slices.Clone(candidates[i:]), candidates[:i]...)
		}
	}
	return candidates
}

// notify invokes the Fleet Manager. A failure is logged and never changes
// the response.
func (h *Handler) notify(ctx context.Context, reason string, pin *string) {
	if err := h.Fleet.Notify(ctx, reason, pin); err != nil {
		log.Printf("notify fleet manager (%s): %v", reason, err)
	}
}
