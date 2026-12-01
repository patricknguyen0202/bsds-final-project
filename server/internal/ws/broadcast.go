package ws

import (
	"encoding/json"

	"github.com/gorilla/websocket"
)

// Prepare JSON-encodes v and builds the WebSocket frame once, so the same
// bytes can go to 30,000 sockets without encoding 30,000 times (architecture
// doc: "Questions will be converted to string once").
func Prepare(v any) (*websocket.PreparedMessage, error) {
	data, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	return websocket.NewPreparedMessage(websocket.TextMessage, data)
}

// Broadcast queues pm on every connection in conns and returns how many took
// it. It never blocks: each socket's own writer goroutine does the network
// write, so all sockets are written in parallel. A socket whose queue is full
// is closed (see Conn.enqueue) and counted as dropped.
func Broadcast(conns []*Conn, pm *websocket.PreparedMessage) (queued, dropped int) {
	for _, c := range conns {
		if c.SendPrepared(pm) == nil {
			queued++
		} else {
			dropped++
		}
	}
	return queued, dropped
}
