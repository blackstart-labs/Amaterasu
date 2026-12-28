package mtproto

import (
	"context"
	"sync"
	"time"
)

// window bounds the requests one account has in flight. A flood wait halves it and
// steady success widens it again, so a transfer settles just under Telegram's limit.
type window struct {
	tokens chan struct{}
	mu     sync.Mutex
	limit  int
	debt   int // tokens to withhold as running requests finish
	streak int
	cut    time.Time
}

func newWindow(limit int) *window {
	w := &window{tokens: make(chan struct{}, limit), limit: limit}
	for range limit {
		w.tokens <- struct{}{}
	}
	return w
}

func (w *window) acquire(ctx context.Context) error {
	select {
	case <-w.tokens:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (w *window) size() int {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.limit
}

// release returns a token taken for a request sent at started.
func (w *window) release(started time.Time, flooded, ok bool) {
	w.mu.Lock()
	defer w.mu.Unlock()
	switch {
	case flooded && started.After(w.cut):
		// Requests sent before the last cut report the same flood again.
		next := max(2, w.limit/2)
		w.debt += w.limit - next
		w.limit, w.streak, w.cut = next, 0, time.Now()
	case ok && w.limit < cap(w.tokens):
		if w.streak++; w.streak >= 4*w.limit {
			w.limit++
			w.streak = 0
			if w.debt > 0 {
				w.debt--
			} else {
				w.tokens <- struct{}{}
			}
		}
	}
	if w.debt > 0 {
		w.debt--
		return
	}
	w.tokens <- struct{}{}
}
