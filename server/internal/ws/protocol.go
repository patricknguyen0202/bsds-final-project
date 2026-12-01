// Package ws is the game server's connection layer: it accepts WebSocket
// connections, keeps them healthy, and sends messages to one player or to
// every player in a game. It knows nothing about quizzes or scoring; it hands
// every client message to a Handler (the gameplay code).
//
// Wire format and close codes come from api.yaml (x-websocket).
package ws

// Close codes (api.yaml x-websocket.closeCodes).
const (
	CloseNormal          = 1000 // game finished, after `final`
	CloseGoingAway       = 1001 // server shutting down
	ClosePolicyViolation = 1008 // first message was not host_claim / join / rejoin
	CloseTryAgainLater   = 1013 // not in api.yaml yet: client could not keep up (send queue full)
	CloseInvalidToken    = 4001
	CloseGameNotFound    = 4004
	CloseNoFirstMessage  = 4008 // nothing identifying within 10 s
	CloseSuperseded      = 4009 // same host or player connected from a newer socket
	CloseRateLimited     = 4029 // rate limit exceeded repeatedly
)

// Message types that may open a connection.
var firstMessageTypes = map[string]bool{
	"host_claim": true,
	"join":       true,
	"rejoin":     true,
}

// Envelope holds the two fields every client message may carry. The handler
// decodes the full message itself from the raw bytes.
type Envelope struct {
	Type  string `json:"type"`
	ReqID string `json:"reqId,omitempty"`
}

// ErrorMessage is the `error` server message (components/schemas/WsError).
type ErrorMessage struct {
	Type        string `json:"type"`
	ReqID       string `json:"reqId,omitempty"`
	RequestType string `json:"requestType,omitempty"`
	Status      int    `json:"status"`
	Code        string `json:"code"`
	Message     string `json:"message"`
}

// NewError builds an `error` reply to the client message env.
func NewError(env Envelope, status int, code, message string) ErrorMessage {
	return ErrorMessage{
		Type:        "error",
		ReqID:       env.ReqID,
		RequestType: env.Type,
		Status:      status,
		Code:        code,
		Message:     message,
	}
}

// HTTP error body for /ws upgrade failures (components/schemas/Error).
type httpError struct {
	Error         string `json:"error"`
	Message       string `json:"message"`
	RetryAfterSec int    `json:"retryAfterSec,omitempty"`
}
