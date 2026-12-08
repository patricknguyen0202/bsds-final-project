// Package game is the gameplay handler for the game server: it implements
// ws.Handler and lifecycle.GameStats. The rules follow
// specs/gameplay-websocket.yaml, and every DynamoDB write goes through Store
// (W3, W4 and W5 in docs/data-storage-spec.md).
package game

import (
	"context"
	"errors"
)

// Store errors. ErrConditionFailed means a conditional write found the game in
// another state (for example already closed by the Fleet Manager). ErrConflict
// means a transaction collided with another one and is safe to retry.
var (
	ErrNotFound        = errors.New("game: not found")
	ErrConditionFailed = errors.New("game: condition failed")
	ErrConflict        = errors.New("game: transaction conflict")
)

// Game statuses stored in the Games table.
const (
	StatusCreated = "CREATED"
	StatusLobby   = "LOBBY"
	StatusPlaying = "PLAYING"
	StatusEnded   = "ENDED"
	StatusExpired = "EXPIRED"
)

// GameRow is the part of a Games item the game server reads at host_claim.
type GameRow struct {
	Pin           string
	GameID        string
	QuizID        string
	ServerID      string
	Status        string
	HostTokenHash string
	MaxPlayers    int
	ReservedSlots int
}

// Question is one quiz question. TimeLimitMs is the Quizzes item's
// timeLimitSec times 1000.
type Question struct {
	Text         string
	Options      []string
	CorrectIndex int
	TimeLimitMs  int
}

// Quiz is a Quizzes item.
type Quiz struct {
	ID        string
	Title     string
	Questions []Question
}

// ResultRow is one leaderboard row written to Results.
type ResultRow struct {
	Position int // 1..N, unique
	Rank     int // competition rank, ties share it
	Username string
	Score    int
}

// FinishInput is everything the end-of-game write needs (W5).
type FinishInput struct {
	Pin         string
	GameID      string
	ServerID    string
	Terminal    string   // ENDED or EXPIRED
	From        []string // statuses the game may be in: LOBBY and PLAYING, or LOBBY
	PlayerCount int
	Held        int         // reservedSlots currently stored for the game
	Results     []ResultRow // written before the status change; empty for EXPIRED
	TTLSec      int64       // row lifetime after the end
}

// Store is the DynamoDB side of gameplay.
type Store interface {
	// GetGame reads Games[pin] with a strongly consistent read.
	GetGame(ctx context.Context, pin string) (GameRow, error)
	// GetQuiz reads Quizzes[quizID].
	GetQuiz(ctx context.Context, quizID string) (Quiz, error)
	// Claim is W3: CREATED to LOBBY for a game placed on serverID.
	Claim(ctx context.Context, pin, serverID string) error
	// Start is W4: LOBBY to PLAYING, shrinking the reservation from max to n.
	Start(ctx context.Context, pin, serverID string, max, n int) error
	// Finish writes the Results rows, then W5: the terminal status and the
	// release of the held slots, in one transaction.
	Finish(ctx context.Context, in FinishInput) error
}
