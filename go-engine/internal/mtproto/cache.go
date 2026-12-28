package mtproto

import (
	"container/list"
	"context"
	"sync"
)

const cachedChunks = 64 // MiB

// chunkKey leaves out the access hash, which differs per bot for the same file.
type chunkKey struct {
	dc     int
	kind   string
	id     int64
	thumb  string
	offset int64
}

type chunkEntry struct {
	key     chunkKey
	done    chan struct{}
	data    []byte
	err     error
	waiters int
	cancel  context.CancelFunc
	place   *list.Element // set once the data is complete
}

// chunkCache shares recent stream chunks: a player's video, track scan, converter and
// subtitles all read the same parts of a file, often at the same moment.
type chunkCache struct {
	ctx     context.Context
	mu      sync.Mutex
	entries map[chunkKey]*chunkEntry
	recent  *list.List
}

func newChunkCache(ctx context.Context) *chunkCache {
	return &chunkCache{ctx: ctx, entries: make(map[chunkKey]*chunkEntry), recent: list.New()}
}

func (c *chunkCache) get(ctx context.Context, key chunkKey, fetch func(context.Context) ([]byte, error)) ([]byte, error) {
	for {
		c.mu.Lock()
		entry := c.entries[key]
		owner := entry == nil
		if owner {
			fetchCtx, cancel := context.WithCancel(c.ctx)
			entry = &chunkEntry{key: key, done: make(chan struct{}), cancel: cancel}
			c.entries[key] = entry
			go c.fill(fetchCtx, entry, fetch)
		} else if entry.place != nil {
			c.recent.MoveToFront(entry.place)
		}
		entry.waiters++
		c.mu.Unlock()

		select {
		case <-entry.done:
			if entry.err != nil && !owner && ctx.Err() == nil {
				continue // another bot's failure; try with this one
			}
			return entry.data, entry.err
		case <-ctx.Done():
			c.mu.Lock()
			entry.waiters--
			if entry.waiters == 0 && entry.place == nil {
				entry.cancel()
				c.drop(entry)
			}
			c.mu.Unlock()
			return nil, ctx.Err()
		}
	}
}

func (c *chunkCache) fill(ctx context.Context, entry *chunkEntry, fetch func(context.Context) ([]byte, error)) {
	defer entry.cancel()
	data, err := fetch(ctx)
	c.mu.Lock()
	defer c.mu.Unlock()
	entry.data, entry.err = data, err
	if err != nil {
		c.drop(entry)
	} else if c.entries[entry.key] == entry {
		entry.place = c.recent.PushFront(entry)
		if c.recent.Len() > cachedChunks {
			c.drop(c.recent.Remove(c.recent.Back()).(*chunkEntry))
		}
	}
	close(entry.done)
}

func (c *chunkCache) drop(entry *chunkEntry) {
	if c.entries[entry.key] == entry {
		delete(c.entries, entry.key)
	}
}
