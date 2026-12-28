package mtproto

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/gotd/td/bin"
	"github.com/gotd/td/telegram"
	"github.com/gotd/td/telegram/uploader"
	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"
)

func testPayload(size int) []byte {
	data := make([]byte, size)
	for i := range data {
		data[i] = byte(i/chunkSize + i)
	}
	return data
}

func readChunk(data []byte, offset int64) []byte {
	return data[offset:min(offset+chunkSize, int64(len(data)))]
}

func helper(fetch chunkFetch, released *atomic.Int64) openSource {
	return func(context.Context) (chunkFetch, func(), error) {
		return fetch, func() { released.Add(1) }, nil
	}
}

func runDownload(t *testing.T, data []byte, sources ...openSource) error {
	t.Helper()
	path := filepath.Join(t.TempDir(), "payload")
	file, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	var last atomic.Int64
	err = downloadChunks(ctx, file, int64(len(data)), sources, func(done int64) error {
		last.Store(max(last.Load(), done))
		return nil
	})
	if err != nil {
		return err
	}
	got, readErr := os.ReadFile(path)
	if readErr != nil || !bytes.Equal(got, data) || last.Load() != int64(len(data)) {
		t.Fatalf("download is damaged: read=%v bytes=%d progress=%d", readErr, len(got), last.Load())
	}
	return nil
}

func TestDownloadSurvivesFailingHelpers(t *testing.T) {
	data := testPayload(40*chunkSize + 123)
	var released, calls atomic.Int64
	flaky := helper(func(_ context.Context, offset int64) ([]byte, error) {
		if calls.Add(1)%3 == 0 {
			return nil, syscall.ECONNRESET
		}
		time.Sleep(2 * time.Millisecond)
		return readChunk(data, offset), nil
	}, &released)
	rejected := helper(func(context.Context, int64) ([]byte, error) {
		return nil, tgerr.New(400, "FILE_REFERENCE_EXPIRED")
	}, &released)
	flooded := helper(func(context.Context, int64) ([]byte, error) {
		return nil, &floodError{until: time.Now().Add(time.Hour), source: -1}
	}, &released)
	offline := func(context.Context) (chunkFetch, func(), error) { return nil, nil, errors.New("no route") }
	if err := runDownload(t, data, rejected, flaky, flooded, offline); err != nil {
		t.Fatal(err)
	}
	if released.Load() != 3 {
		t.Fatalf("released %d of 3 opened helpers", released.Load())
	}
}

func TestDownloadRepeatsChunksStuckOnOneHelper(t *testing.T) {
	previous := hedgeAfter
	hedgeAfter = 50 * time.Millisecond
	defer func() { hedgeAfter = previous }()
	data := testPayload(20 * chunkSize)
	var released atomic.Int64
	stuck := helper(func(ctx context.Context, _ int64) ([]byte, error) {
		<-ctx.Done()
		return nil, ctx.Err()
	}, &released)
	healthy := helper(func(_ context.Context, offset int64) ([]byte, error) {
		time.Sleep(5 * time.Millisecond)
		return readChunk(data, offset), nil
	}, &released)
	begin := time.Now()
	if err := runDownload(t, data, stuck, healthy); err != nil {
		t.Fatal(err)
	}
	if elapsed := time.Since(begin); elapsed > 5*time.Second {
		t.Fatalf("a stuck helper held the download for %s", elapsed)
	}
}

func TestDownloadStopsWhenTelegramKeepsFailing(t *testing.T) {
	previous := maxServerSilence
	maxServerSilence = 300 * time.Millisecond
	defer func() { maxServerSilence = previous }()
	var released atomic.Int64
	broken := helper(func(context.Context, int64) ([]byte, error) {
		return nil, tgerr.New(-503, "Timeout")
	}, &released)
	if err := runDownload(t, testPayload(3*chunkSize), broken, broken); err == nil || failureReason(err) != "Timeout" {
		t.Fatalf("wrong reason: %v", err)
	}
}

func TestDownloadReportsWhyEveryHelperFailed(t *testing.T) {
	var released atomic.Int64
	flooded := helper(func(context.Context, int64) ([]byte, error) {
		return nil, &floodError{until: time.Now().Add(time.Hour), source: -1}
	}, &released)
	rejected := helper(func(context.Context, int64) ([]byte, error) {
		return nil, fmt.Errorf("invoke pool: %w", tgerr.New(400, "FILE_REFERENCE_EXPIRED"))
	}, &released)
	data := testPayload(3 * chunkSize)
	if err := runDownload(t, data, flooded, rejected); err == nil || failureReason(err) != "FILE_REFERENCE_EXPIRED" {
		t.Fatalf("wrong reason: %v", err)
	}
	var wait *floodError
	if err := runDownload(t, data, flooded); !errors.As(err, &wait) || wait.source != 0 {
		t.Fatalf("cooldown lost its helper: %v", err)
	}
}

func TestDownloadStopsOnCancel(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	var released atomic.Int64
	source := helper(func(ctx context.Context, _ int64) ([]byte, error) {
		cancel()
		<-ctx.Done()
		return nil, ctx.Err()
	}, &released)
	err := downloadChunks(ctx, nil, 10*chunkSize, []openSource{source}, func(int64) error { return nil })
	if !errors.Is(err, context.Canceled) || released.Load() != 1 {
		t.Fatalf("cancel: %v, released %d", err, released.Load())
	}
}

func TestDownloadKeepsSeveralRequestsPerHelper(t *testing.T) {
	data := testPayload(32 * chunkSize)
	var released, active, peak atomic.Int64
	source := helper(func(_ context.Context, offset int64) ([]byte, error) {
		now := active.Add(1)
		defer active.Add(-1)
		for old := peak.Load(); now > old && !peak.CompareAndSwap(old, now); old = peak.Load() {
		}
		time.Sleep(20 * time.Millisecond)
		return readChunk(data, offset), nil
	}, &released)
	if err := runDownload(t, data, source); err != nil {
		t.Fatal(err)
	}
	if peak.Load() != requestsPerSource {
		t.Fatalf("peak of %d requests, want %d", peak.Load(), requestsPerSource)
	}
}

func TestUploadResendsOnlyFailedParts(t *testing.T) {
	w := &worker{uploads: newWindow(uploadPoolSize)}
	var calls, saved atomic.Int64
	next := telegram.InvokeFunc(func(_ context.Context, input bin.Encoder, output bin.Decoder) error {
		if _, ok := input.(*tg.UploadSaveBigFilePartRequest); !ok {
			return fmt.Errorf("unexpected request %T", input)
		}
		if calls.Add(1)%5 == 0 {
			return syscall.ECONNRESET
		}
		saved.Add(1)
		output.(*tg.BoolBox).Bool = &tg.BoolTrue{}
		return nil
	})
	data := testPayload(12 * chunkSize)
	file, err := uploader.NewUploader(tg.NewClient(w.retryParts(next))).WithThreads(uploadPoolSize).
		WithPartSize(512*1024).FromBytes(context.Background(), "a.bin", data)
	if err != nil {
		t.Fatal(err)
	}
	if big, ok := file.(*tg.InputFileBig); !ok || big.Parts != 24 || saved.Load() != 24 {
		t.Fatalf("upload is incomplete: %#v, %d parts saved", file, saved.Load())
	}
	if w.retries.Load() != calls.Load()-24 || w.floods.Load() != 0 {
		t.Fatalf("counted %d retries and %d floods in %d calls", w.retries.Load(), w.floods.Load(), calls.Load())
	}
}

func TestUploadStopsOnPermanentErrorAndLongFlood(t *testing.T) {
	for _, failure := range []error{tgerr.New(400, "FILE_PARTS_INVALID"), tgerr.New(420, "FLOOD_WAIT_600")} {
		calls := 0
		w := &worker{uploads: newWindow(uploadPoolSize)}
		err := w.retryParts(telegram.InvokeFunc(func(context.Context, bin.Encoder, bin.Decoder) error {
			calls++
			return failure
		}))(context.Background(), &tg.UploadSaveBigFilePartRequest{}, nil)
		if err == nil || calls != 1 {
			t.Fatalf("%v was sent %d times: %v", failure, calls, err)
		}
	}
}

func TestFailureReasonHidesPathsAndAddresses(t *testing.T) {
	_, err := os.Open(filepath.Join(t.TempDir(), "private-name"))
	if reason := failureReason(err); reason == "" || bytes.Contains([]byte(reason), []byte("private-name")) {
		t.Fatalf("unsafe reason %q", reason)
	}
}
