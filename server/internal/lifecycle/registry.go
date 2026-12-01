// Package lifecycle runs the game server's startup, heartbeat and health
// reporting. The DynamoDB writes themselves (W2 registration and W8 heartbeat
// in docs/data-storage-spec.md) live behind the Registry interface, which the
// storage code implements.
package lifecycle

import (
	"context"
	"errors"
	"log"
)

// ServerInfo is what the server registers about itself (Servers row).
type ServerInfo struct {
	ServerID string // EC2 instance ID
	Address  string // ws://{publicIp}:8080 (the Directory appends /ws)
	AZ       string
	Capacity int
	Version  string // Docker image tag
}

// ErrNotRegistered means the Servers row is gone (W8's attribute_exists
// condition failed), so the Fleet Manager has removed this server.
var ErrNotRegistered = errors.New("lifecycle: server row no longer exists")

// Registry is the storage side of the server lifecycle.
type Registry interface {
	// Register is W2: fail this server's old CREATED/LOBBY/PLAYING games
	// (W7b), then put the Servers row with status ACTIVE and reserved 0.
	Register(ctx context.Context, info ServerInfo) error
	// Heartbeat is W8: SET heartbeatAt, connected, gameCount with condition
	// attribute_exists(serverId). Return ErrNotRegistered if the condition fails.
	Heartbeat(ctx context.Context, serverID string, connected, gameCount int) error
}

// LogRegistry is a stand-in Registry for local runs and tests. It only logs.
type LogRegistry struct{ Quiet bool }

func (r LogRegistry) Register(_ context.Context, info ServerInfo) error {
	log.Printf("registry(log): register %+v", info)
	return nil
}

func (r LogRegistry) Heartbeat(_ context.Context, id string, connected, games int) error {
	if !r.Quiet {
		log.Printf("registry(log): heartbeat %s connected=%d games=%d", id, connected, games)
	}
	return nil
}
