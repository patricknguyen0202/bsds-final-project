package directory

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"time"

	"github.com/aws/aws-lambda-go/events"
)

// goneMessage is the GameGone message for each terminal status.
var goneMessage = map[string]string{
	statusEnded:   "The game has ended.",
	statusFailed:  "The game server hosting this game failed.",
	statusExpired: "The game expired before it started.",
}

// listQuizzes serves GET /quizzes. nextToken is base64url of the JSON
// LastEvaluatedKey, or null on the last page.
func (h *Handler) listQuizzes(ctx context.Context, in input, l *logLine) events.APIGatewayV2HTTPResponse {
	quizzes, last, err := h.Store.ListQuizzes(ctx, in.limit, in.start)
	if err != nil {
		return internalError(l, err)
	}
	var next *string
	if last != nil {
		b, _ := json.Marshal(map[string]map[string]string{"quizId": {"S": last["quizId"]}}) // a map of strings always marshals
		tok := base64.RawURLEncoding.EncodeToString(b)
		next = &tok
	}
	return respond(http.StatusOK, struct {
		Quizzes   []QuizSummary `json:"quizzes"`
		NextToken *string       `json:"nextToken"`
	}{quizzes, next}, nil)
}

// getQuiz serves GET /quizzes/{quizId}.
func (h *Handler) getQuiz(ctx context.Context, in input, l *logLine) events.APIGatewayV2HTTPResponse {
	q, ok, err := h.Store.GetQuiz(ctx, in.quizID)
	if err != nil {
		return internalError(l, err)
	}
	if !ok {
		return fail(l, http.StatusNotFound, apiError{Code: codeNotFound, Message: "Quiz " + in.quizID + " not found"})
	}
	return respond(http.StatusOK, q, nil)
}

// getGame serves GET /games/{pin} and GET /games/{pin}/results, which read
// the same item and differ only in what each status returns.
func (h *Handler) getGame(ctx context.Context, route string, in input, l *logLine) events.APIGatewayV2HTTPResponse {
	g, ok, err := h.Store.GetGame(ctx, in.pin)
	live := g.Status == statusCreated || g.Status == statusLobby || g.Status == statusPlaying
	results := route == routeGetResults
	switch {
	case err != nil:
		return internalError(l, err)
	case !ok:
		return fail(l, http.StatusNotFound, apiError{Code: codeNotFound, Message: "Game " + in.pin + " not found"})
	case live && !results:
		return respond(http.StatusOK, struct {
			Pin      string `json:"pin"`
			WsURL    string `json:"wsUrl"`
			Status   string `json:"status"`
			Joinable bool   `json:"joinable"`
		}{g.Pin, g.WsURL, g.Status, g.Status == statusLobby}, nil)
	case live:
		return fail(l, http.StatusConflict, apiError{Code: codeNotFinished, Message: "Game " + in.pin + " is still " + g.Status + "."})
	case g.Status == statusEnded && results:
		// Results are written before the game turns ENDED (W5), so an
		// ENDED game always has its rows and its terminal attributes.
		if g.EndedAt == nil || g.PlayerCount == nil {
			return internalError(l, errors.New("game "+in.pin+" is ENDED without endedAt or playerCount"))
		}
		rows, err := h.Store.TopResults(ctx, g.GameID, in.limit)
		if err != nil {
			return internalError(l, err)
		}
		return respond(http.StatusOK, struct {
			Pin         string      `json:"pin"`
			GameID      string      `json:"gameId"`
			QuizID      string      `json:"quizId"`
			EndedAt     string      `json:"endedAt"`
			PlayerCount int         `json:"playerCount"`
			Leaderboard []ResultRow `json:"leaderboard"`
		}{g.Pin, g.GameID, g.QuizID, time.Unix(*g.EndedAt, 0).UTC().Format(time.RFC3339), *g.PlayerCount, rows}, nil)
	case goneMessage[g.Status] != "":
		return respond(http.StatusGone, struct {
			Pin     string `json:"pin"`
			Status  string `json:"status"`
			Message string `json:"message"`
		}{g.Pin, g.Status, goneMessage[g.Status]}, nil)
	default:
		return internalError(l, fmt.Errorf("game %s has unknown status %q", in.pin, g.Status))
	}
}
