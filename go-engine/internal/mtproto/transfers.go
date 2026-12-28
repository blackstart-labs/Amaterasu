package mtproto

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"time"

	"amaterasu/go-engine/internal/ipc"

	"github.com/gotd/td/bin"
	"github.com/gotd/td/telegram"
	"github.com/gotd/td/telegram/uploader"
	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"
)

type transferEvents struct {
	*ipc.TransferEvents
	current, total atomic.Int64
}

func (e *transferEvents) report(current, total int64) error {
	e.current.Store(current)
	e.total.Store(total)
	return e.Progress(current, total)
}

func (e *transferEvents) Chunk(_ context.Context, state uploader.ProgressState) error {
	return e.report(state.Uploaded, state.Total)
}

// keepAlive repeats the last progress so Python's reader does not time out during retries.
func (e *transferEvents) keepAlive(ctx context.Context) {
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if e.Progress(e.current.Load(), e.total.Load()) != nil {
				return
			}
		}
	}
}

func (e *transferEvents) finish(result any, err error) {
	var wait *floodError
	if errors.As(err, &wait) {
		e.Complete(map[string]any{"status": "cooldown", "retry_after": wait.seconds(), "source": wait.source})
		return
	}
	if err != nil {
		e.Complete(map[string]any{"status": "failed", "error": failureReason(err)})
		return
	}
	e.Finish(result, nil)
}

// failureReason keeps only the root cause: outer errors can carry paths and addresses.
func failureReason(err error) string {
	if rpc, ok := tgerr.As(err); ok {
		return rpc.Type
	}
	for next := errors.Unwrap(err); next != nil; next = errors.Unwrap(err) {
		err = next
	}
	return err.Error()
}

// permanent reports Telegram rejections that a retry on the same account cannot fix.
func permanent(err error) bool {
	rpc, ok := tgerr.As(err)
	return ok && rpc.Code >= 400 && rpc.Code < 500 && rpc.Code != 420
}

func pause(ctx context.Context, delay time.Duration) error {
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-timer.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// serverError reports a fault inside Telegram (such as -503 Timeout), not in the helper.
func serverError(err error) bool {
	rpc, ok := tgerr.As(err)
	return ok && (rpc.Code >= 500 || rpc.Code <= -500)
}

// waitCooldown sits out a short flood wait and returns a long one to the caller.
func (w *worker) waitCooldown(ctx context.Context, longest time.Duration) error {
	for wait := w.cooldown(); wait != nil; wait = w.cooldown() {
		if time.Until(wait.until) > longest {
			return wait
		}
		if err := pause(ctx, time.Until(wait.until)); err != nil {
			return err
		}
	}
	return nil
}

const (
	maxCooldown    = 20 * time.Second
	streamCooldown = 3 * time.Second // a viewer is waiting; Python can use another bot
	partTimeout    = 30 * time.Second
	partAttempts   = 4
	partFloods     = 20
	// A helper that fails for this long without one success leaves the download.
	maxSourceSilence = 20 * time.Second
)

// Telegram's own faults hit every helper at once, and leaving would discard the whole file.
var maxServerSilence = 90 * time.Second

// retryDelay resends at once after the first failure: Telegram's media servers drop
// connections all the time, and waiting after each drop costs more than the transfer.
func retryDelay(failures int) time.Duration {
	return min(time.Duration(failures-1)*250*time.Millisecond, 2*time.Second)
}

// hedgeAfter is how old a request must be before an idle helper repeats its chunk.
var hedgeAfter = 3 * time.Second

// retryParts resends failed upload parts: gotd's uploader drops the whole file on one error.
func (w *worker) retryParts(next tg.Invoker) telegram.InvokeFunc {
	return func(ctx context.Context, input bin.Encoder, output bin.Decoder) error {
		switch input.(type) {
		case *tg.UploadSaveBigFilePartRequest, *tg.UploadSaveFilePartRequest:
		default:
			return next.Invoke(ctx, input, output)
		}
		failures, floods := 0, 0
		for {
			if err := w.waitCooldown(ctx, maxCooldown); err != nil {
				return err
			}
			if err := w.uploads.acquire(ctx); err != nil {
				return err
			}
			started := time.Now()
			attempt, cancel := context.WithTimeout(ctx, partTimeout)
			err := w.recordFlood(next.Invoke(attempt, input, output))
			cancel()
			var wait *floodError
			flooded := errors.As(err, &wait)
			w.uploads.release(started, flooded, err == nil)
			if err == nil || ctx.Err() != nil || permanent(err) {
				return err
			}
			if flooded {
				w.floods.Add(1)
				if floods++; floods >= partFloods {
					return err
				}
				continue
			}
			if failures++; failures >= partAttempts {
				return err
			}
			w.retries.Add(1)
			if err := pause(ctx, retryDelay(failures)); err != nil {
				return err
			}
		}
	}
}

func (e *Engine) Download(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Path    string
		Sources []MediaRange
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 256*1024)).Decode(&req); err != nil ||
		!filepath.IsAbs(req.Path) || filepath.Base(req.Path) != "payload" ||
		len(req.Sources) == 0 || len(req.Sources) > 32 {
		http.Error(w, "invalid download", http.StatusBadRequest)
		return
	}
	first := req.Sources[0]
	for _, source := range req.Sources {
		if !source.valid() || source.ID != first.ID || source.Kind != first.Kind || source.Size != first.Size ||
			source.Start != 0 || source.End != first.Size-1 {
			http.Error(w, "invalid download source", http.StatusBadRequest)
			return
		}
	}
	updates := &transferEvents{TransferEvents: ipc.Events(w)}
	updates.total.Store(first.Size)
	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()
	go updates.keepAlive(ctx)
	err := e.downloadFile(ctx, req.Path, req.Sources, updates)
	updates.finish(first.Size, err)
}

func (e *Engine) downloadFile(ctx context.Context, path string, sources []MediaRange, updates *transferEvents) error {
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return err
	}
	defer file.Close()
	open := make([]openSource, len(sources))
	for index, source := range sources {
		open[index] = func(ctx context.Context) (chunkFetch, func(), error) {
			setup, stop := context.WithTimeout(ctx, 20*time.Second)
			defer stop()
			w, err := e.getWorker(setup, source.Credentials)
			if err != nil {
				return nil, nil, err
			}
			if err := w.waitCooldown(setup, maxCooldown); err != nil {
				w.release()
				return nil, nil, err
			}
			rpc, err := w.mediaClient(setup, source.DC)
			if err != nil {
				w.release()
				return nil, nil, err
			}
			location := source.location()
			return func(ctx context.Context, offset int64) ([]byte, error) {
				if err := w.waitCooldown(ctx, maxCooldown); err != nil {
					return nil, err
				}
				return w.fetch(ctx, rpc, w.downloads, location, offset, partTimeout)
			}, w.release, nil
		}
	}
	size := sources[0].Size
	if err := downloadChunks(ctx, file, size, open, func(done int64) error {
		return updates.report(done, size)
	}); err != nil {
		return err
	}
	// No fsync: a crash discards the task anyway, and flushing gigabytes stalls the upload.
	return file.Close()
}

type chunkFetch func(ctx context.Context, offset int64) ([]byte, error)

// openSource prepares one helper; release must be called once it is no longer used.
type openSource func(ctx context.Context) (fetch chunkFetch, release func(), err error)

// downloadChunks shares the chunks of a file between helpers. A failed chunk goes back to
// the queue, and a helper that keeps failing leaves its work to the others.
func downloadChunks(ctx context.Context, file io.WriterAt, size int64, sources []openSource, progress func(int64) error) error {
	ctx, stop := context.WithCancelCause(ctx)
	defer stop(nil)
	total := (size + chunkSize - 1) / chunkSize
	// A chunk has one place in each queue and returns to it on failure, so sends never block.
	queue, hedges := make(chan int64, total), make(chan int64, total)
	started := make([]atomic.Int64, total)
	saved := make([]atomic.Bool, total)
	for chunk := range total {
		queue <- chunk
		if len(sources) > 1 {
			hedges <- chunk
		}
	}
	var written, remaining atomic.Int64
	remaining.Store(total)
	finished := errors.New("download finished")

	// next prefers fresh chunks; near the end it repeats chunks stuck on a slow helper.
	next := func(ctx context.Context) (int64, chan int64, bool) {
		select {
		case chunk := <-queue:
			return chunk, queue, true
		default:
		}
		for {
			select {
			case <-ctx.Done():
				return 0, nil, false
			case chunk := <-queue:
				return chunk, queue, true
			case chunk := <-hedges:
				if saved[chunk].Load() {
					continue
				}
				if pause(ctx, time.Until(time.Unix(0, started[chunk].Load()).Add(hedgeAfter))) != nil {
					return 0, nil, false
				}
				if !saved[chunk].Load() {
					return chunk, hedges, true
				}
			}
		}
	}

	failed := make([]error, len(sources))
	var helpers sync.WaitGroup
	for index, open := range sources {
		helpers.Go(func() {
			fetch, release, err := open(ctx)
			if err != nil {
				failed[index] = sourceError(err, index)
				return
			}
			defer release()
			ctx, retire := context.WithCancelCause(ctx)
			defer retire(nil)
			var failures, lastSuccess atomic.Int64
			lastSuccess.Store(time.Now().UnixNano())
			var requests sync.WaitGroup
			for range requestsPerSource {
				requests.Go(func() {
					for {
						chunk, origin, ok := next(ctx)
						if !ok {
							return
						}
						if origin == queue {
							started[chunk].Store(time.Now().UnixNano())
						}
						offset := chunk * chunkSize
						length := min(chunkSize, size-offset)
						data, err := fetch(ctx, offset)
						if err == nil && int64(len(data)) < length {
							err = io.ErrUnexpectedEOF
						}
						if err != nil {
							origin <- chunk
							if ctx.Err() != nil {
								return
							}
							var wait *floodError
							if errors.As(err, &wait) {
								if time.Until(wait.until) > maxCooldown {
									retire(err)
									return
								}
								continue // the next fetch waits for the cooldown
							}
							count := failures.Add(1)
							patience := maxSourceSilence
							if serverError(err) {
								patience = maxServerSilence
							}
							if permanent(err) || time.Since(time.Unix(0, lastSuccess.Load())) > patience {
								retire(err)
								return
							}
							// One drop fails every request on that connection, so count drops.
							_ = pause(ctx, retryDelay(int((count+fileConnRequests-1)/fileConnRequests)))
							continue
						}
						failures.Store(0)
						lastSuccess.Store(time.Now().UnixNano())
						if saved[chunk].Load() {
							continue
						}
						if _, err := file.WriteAt(data[:length], offset); err != nil {
							stop(err)
							return
						}
						if saved[chunk].Swap(true) {
							continue
						}
						if err := progress(written.Add(length)); err != nil {
							stop(err)
							return
						}
						if remaining.Add(-1) == 0 {
							stop(finished)
							return
						}
					}
				})
			}
			requests.Wait()
			failed[index] = sourceError(context.Cause(ctx), index)
		})
	}
	helpers.Wait()
	if remaining.Load() == 0 {
		return nil
	}
	if err := context.Cause(ctx); err != nil {
		return err
	}
	// Every helper gave up. Report a plain failure before a cooldown, which hides the cause.
	var wait *floodError
	for _, err := range failed {
		if !errors.As(err, &wait) {
			return err
		}
	}
	return failed[0]
}

func sourceError(err error, index int) error {
	var wait *floodError
	if errors.As(err, &wait) {
		return &floodError{until: wait.until, source: index}
	}
	return err
}

func (e *Engine) Upload(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Credentials
		Path string
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 16*1024)).Decode(&req); err != nil ||
		!filepath.IsAbs(req.Path) || req.AppID <= 0 || req.AppHash == "" || req.Token == "" {
		http.Error(w, "invalid upload", http.StatusBadRequest)
		return
	}
	updates := &transferEvents{TransferEvents: ipc.Events(w)}
	info, err := os.Stat(req.Path)
	if err != nil || !info.Mode().IsRegular() || info.Size() <= 0 || info.Size() > 2*1024*1024*1024 {
		updates.finish(nil, errors.New("unsupported upload file"))
		return
	}
	worker, err := e.getWorker(r.Context(), req.Credentials)
	if err != nil {
		updates.finish(nil, err)
		return
	}
	defer worker.release()
	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()
	updates.total.Store(info.Size())
	go updates.keepAlive(ctx)
	floods, retries := worker.floods.Load(), worker.retries.Load()
	file, err := worker.client.Uploader().WithPartSize(512*1024).
		WithProgress(updates).FromPath(ctx, req.Path)
	if err != nil {
		updates.finish(nil, err)
		return
	}
	result := map[string]any{
		"floods": worker.floods.Load() - floods, "retries": worker.retries.Load() - retries,
		"window": worker.uploads.size(),
	}
	switch uploaded := file.(type) {
	case *tg.InputFileBig:
		result["id"], result["parts"], result["name"] = uploaded.ID, uploaded.Parts, uploaded.Name
		updates.finish(result, nil)
	case *tg.InputFile:
		result["id"], result["parts"], result["name"] = uploaded.ID, uploaded.Parts, uploaded.Name
		result["md5_checksum"] = uploaded.MD5Checksum
		updates.finish(result, nil)
	default:
		updates.finish(nil, errors.New("unsupported upload result"))
	}
}
