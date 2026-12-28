package mtproto

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"
)

func TestChunkCacheSharesOneFetchAndKeepsRecentChunks(t *testing.T) {
	c := newChunkCache(t.Context())
	var calls atomic.Int64
	release := make(chan struct{})
	fetch := func(context.Context) ([]byte, error) {
		calls.Add(1)
		<-release
		return []byte("x"), nil
	}
	results := make(chan error, 5)
	for range 5 {
		go func() {
			data, err := c.get(t.Context(), chunkKey{id: 1}, fetch)
			if err == nil && string(data) != "x" {
				err = errors.New("wrong data")
			}
			results <- err
		}()
	}
	close(release)
	for range 5 {
		if err := <-results; err != nil {
			t.Fatal(err)
		}
	}
	if calls.Load() != 1 {
		t.Fatalf("%d fetches for one chunk", calls.Load())
	}
	for offset := range int64(cachedChunks) {
		_, _ = c.get(t.Context(), chunkKey{id: 2, offset: offset}, fetch)
	}
	if len(c.entries) != cachedChunks || c.recent.Len() != cachedChunks || c.entries[chunkKey{id: 1}] != nil {
		t.Fatalf("cache holds %d entries", len(c.entries))
	}
}

func TestChunkCacheStopsOnlyWhenEveryReaderLeft(t *testing.T) {
	c := newChunkCache(t.Context())
	stopped := make(chan struct{})
	started := make(chan struct{})
	fetch := func(ctx context.Context) ([]byte, error) {
		close(started)
		<-ctx.Done()
		close(stopped)
		return nil, ctx.Err()
	}
	first, leaveFirst := context.WithCancel(t.Context())
	second, leaveSecond := context.WithCancel(t.Context())
	left := make(chan error, 2)
	go func() { _, err := c.get(first, chunkKey{}, fetch); left <- err }()
	<-started
	go func() { _, err := c.get(second, chunkKey{}, fetch); left <- err }()
	for joined := false; !joined; time.Sleep(time.Millisecond) {
		c.mu.Lock()
		joined = c.entries[chunkKey{}].waiters == 2
		c.mu.Unlock()
	}
	leaveFirst()
	<-left
	select {
	case <-stopped:
		t.Fatal("one reader leaving stopped the other's fetch")
	case <-time.After(20 * time.Millisecond):
	}
	leaveSecond()
	<-left
	<-stopped
}

func TestChunkCacheRetriesAnotherReadersFailure(t *testing.T) {
	c := newChunkCache(t.Context())
	started, fail := make(chan struct{}), make(chan struct{})
	go func() {
		_, _ = c.get(t.Context(), chunkKey{}, func(context.Context) ([]byte, error) {
			close(started)
			<-fail
			return nil, errors.New("flooded")
		})
	}()
	<-started
	go func() { time.Sleep(10 * time.Millisecond); close(fail) }()
	data, err := c.get(t.Context(), chunkKey{}, func(context.Context) ([]byte, error) { return []byte("ok"), nil })
	if err != nil || string(data) != "ok" {
		t.Fatalf("got %q, %v", data, err)
	}
}
