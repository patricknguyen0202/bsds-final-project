package ws

import (
	"encoding/json"
	"errors"
	"net"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
)

// ErrClosed is returned by Send after the connection started closing.
var ErrClosed = errors.New("ws: connection closed")

// outMsg is one item in a connection's send queue: a data frame, or a request
// to close. Putting the close request in the same queue guarantees that
// messages sent before CloseWith (for example `final`) reach the client first.
type outMsg struct {
	prepared  *websocket.PreparedMessage // broadcast frame, encoded once for everyone
	data      []byte                     // personal message
	closeCode int                        // non-zero: send a close frame and stop
	reason    string
}

// Conn is one client socket. Each Conn runs two goroutines:
//   - readLoop: reads frames, enforces the first-message timeout, the pong
//     deadline and the rate limit, and calls the Handler;
//   - writeLoop: the only goroutine that writes data frames. It drains the
//     send queue and sends a ping every PingInterval.
//
// Send, Broadcast and CloseWith never block, so a slow client cannot stall the
// game loop or other players.
type Conn struct {
	ID         uint64
	RemoteAddr string

	srv  *Server
	ws   *websocket.Conn
	send chan outMsg

	closeOnce sync.Once
	closing   chan struct{} // closed when CloseWith is first called
	readDone  chan struct{} // closed when readLoop returns

	attached atomic.Bool // the first message was accepted

	mu      sync.Mutex
	session any // set by the Handler (for example the player or host it belongs to)

	// rate limit state, only touched by readLoop
	winStart   time.Time
	winCount   int
	winWarned  bool
	badWindows int
}

// Session returns the value the Handler stored with SetSession.
func (c *Conn) Session() any {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.session
}

// SetSession lets the Handler attach its own state to the connection.
func (c *Conn) SetSession(v any) {
	c.mu.Lock()
	c.session = v
	c.mu.Unlock()
}

// Send JSON-encodes v and queues it for this connection only.
func (c *Conn) Send(v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return c.enqueue(outMsg{data: data})
}

// SendPrepared queues a frame that was encoded once (see Prepare).
func (c *Conn) SendPrepared(pm *websocket.PreparedMessage) error {
	return c.enqueue(outMsg{prepared: pm})
}

func (c *Conn) enqueue(m outMsg) error {
	select {
	case <-c.closing:
		return ErrClosed
	default:
	}
	select {
	case c.send <- m:
		return nil
	default:
		// The client is not reading fast enough. Drop it rather than block the
		// sender; the player keeps their score and can rejoin.
		c.srv.stats.slowConsumerCloses.Add(1)
		c.CloseWith(CloseTryAgainLater, "send queue full")
		return ErrClosed
	}
}

// CloseWith sends a close frame with code after the messages already queued,
// then closes the socket. Safe to call more than once and from any goroutine.
func (c *Conn) CloseWith(code int, reason string) {
	c.closeOnce.Do(func() {
		close(c.closing)
		select {
		case c.send <- outMsg{closeCode: code, reason: reason}:
		default:
			// Queue full: the writer is stuck on a slow socket. Do not wait for it
			// (WriteControl would block the caller, often a broadcast, until the
			// writer frees up). Drop the TCP connection instead; the stuck write
			// fails at once and the client sees an abnormal close and rejoins.
			_ = c.ws.Close()
		}
	})
}

func (c *Conn) isClosing() bool {
	select {
	case <-c.closing:
		return true
	default:
		return false
	}
}

// closeNow is used by readLoop when it is about to return (nothing useful is
// queued): write the close frame directly instead of through the queue.
func (c *Conn) closeNow(code int, reason string) {
	c.closeOnce.Do(func() {
		close(c.closing)
		_ = c.ws.WriteControl(websocket.CloseMessage,
			websocket.FormatCloseMessage(code, reason), time.Now().Add(time.Second))
	})
}

func (c *Conn) writeLoop() {
	cfg := c.srv.cfg
	ping := time.NewTicker(cfg.PingInterval)
	defer func() {
		ping.Stop()
		_ = c.ws.Close()
	}()

	for {
		select {
		case m := <-c.send:
			_ = c.ws.SetWriteDeadline(time.Now().Add(cfg.WriteTimeout))
			if m.closeCode != 0 {
				_ = c.ws.WriteMessage(websocket.CloseMessage,
					websocket.FormatCloseMessage(m.closeCode, m.reason))
				// Give the client a moment to answer with its own close frame, so
				// the TCP connection ends cleanly instead of with a reset.
				_ = c.ws.SetReadDeadline(time.Now().Add(cfg.CloseGrace))
				select {
				case <-c.readDone:
				case <-time.After(cfg.CloseGrace):
				}
				return
			}
			var err error
			if m.prepared != nil {
				err = c.ws.WritePreparedMessage(m.prepared)
			} else {
				err = c.ws.WriteMessage(websocket.TextMessage, m.data)
			}
			if err != nil {
				return
			}
		case <-ping.C:
			if err := c.ws.WriteControl(websocket.PingMessage, nil,
				time.Now().Add(cfg.WriteTimeout)); err != nil {
				return
			}
		case <-c.readDone:
			return
		}
	}
}

func (c *Conn) readLoop() {
	cfg := c.srv.cfg
	defer func() {
		close(c.readDone)
		c.srv.remove(c)
		if c.attached.Load() {
			c.srv.handler.OnClose(c)
		}
	}()

	c.ws.SetReadLimit(cfg.MaxMessageBytes)
	_ = c.ws.SetReadDeadline(time.Now().Add(cfg.FirstMessageTimeout))
	// Connection health: every pong (and every message) pushes the read
	// deadline out by PongWait. Two missed pongs means the deadline passes,
	// ReadMessage fails, and the player is treated as disconnected.
	// Before the first message, pongs do not count: the client must identify
	// itself within FirstMessageTimeout even if it answers pings.
	c.ws.SetPongHandler(func(string) error {
		if c.attached.Load() && !c.isClosing() {
			_ = c.ws.SetReadDeadline(time.Now().Add(cfg.PongWait))
		}
		return nil
	})

	for {
		kind, data, err := c.ws.ReadMessage()
		if err != nil {
			var ne net.Error
			if errors.As(err, &ne) && ne.Timeout() && !c.isClosing() {
				if c.attached.Load() {
					c.srv.stats.pongTimeouts.Add(1)
				} else {
					c.srv.stats.firstMessageTimeouts.Add(1)
					c.closeNow(CloseNoFirstMessage, "no host_claim, join or rejoin within 10 s")
				}
			}
			return
		}
		if c.isClosing() {
			continue // keep reading only to receive the client's close frame
		}

		if !c.allow() {
			continue
		}

		var env Envelope
		if kind != websocket.TextMessage || json.Unmarshal(data, &env) != nil || env.Type == "" {
			_ = c.Send(NewError(env, 400, "INVALID_MESSAGE", "expected a JSON text frame with a type field"))
			if !c.attached.Load() {
				c.CloseWith(ClosePolicyViolation, "first message must be host_claim, join or rejoin")
			}
			continue
		}

		if !c.attached.Load() {
			if !firstMessageTypes[env.Type] {
				_ = c.Send(NewError(env, 400, "INVALID_MESSAGE", "first message must be host_claim, join or rejoin"))
				c.CloseWith(ClosePolicyViolation, "first message must be host_claim, join or rejoin")
				continue
			}
			c.attached.Store(true)
		}
		_ = c.ws.SetReadDeadline(time.Now().Add(cfg.PongWait))
		c.srv.handler.OnMessage(c, env, data)
	}
}

// allow applies the per-connection rate limit (api.yaml: more than 20
// messages per second gets RATE_LIMITED). The count resets every second. The
// first extra message in a second gets one RATE_LIMITED error; the rest are
// dropped silently so a flood cannot make the server flood back. After
// RateLimitStrikes seconds in a row over the limit, the socket closes with 4029.
func (c *Conn) allow() bool {
	cfg := c.srv.cfg
	now := time.Now()
	if elapsed := now.Sub(c.winStart); elapsed >= time.Second {
		if !c.winWarned || elapsed >= 2*time.Second {
			c.badWindows = 0 // the last second was fine, or a quiet second passed
		}
		c.winStart, c.winCount, c.winWarned = now, 0, false
	}
	c.winCount++
	if c.winCount <= cfg.RateLimitPerSec {
		return true
	}
	if !c.winWarned {
		c.winWarned = true
		c.badWindows++
		if c.badWindows >= cfg.RateLimitStrikes {
			c.srv.stats.rateLimitCloses.Add(1)
			c.CloseWith(CloseRateLimited, "rate limit exceeded repeatedly")
			return false
		}
		_ = c.Send(ErrorMessage{Type: "error", Status: 429, Code: "RATE_LIMITED",
			Message: "more than 20 messages per second"})
	}
	return false
}
