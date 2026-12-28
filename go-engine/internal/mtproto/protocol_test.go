package mtproto

import (
	"bytes"
	"context"
	"crypto/md5"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"amaterasu/go-engine/internal/ipc"

	"github.com/gotd/td/telegram"
	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"
	"github.com/gotd/td/tgtest"
	"github.com/gotd/td/tgtest/cluster"
	"github.com/gotd/td/transport"
)

// fakeTelegram is a local MTProto server, so these tests use real connections and encryption.
type fakeTelegram struct {
	data      []byte
	delay     time.Duration
	dropEvery int64 // close the connection on every nth file request
	flood     atomic.Bool
	refuse    int64 // answer -503 to whole-chunk requests at this offset
	requests  atomic.Int64
	mu        sync.Mutex
	parts     map[int][]byte
}

func (f *fakeTelegram) reply(server *tgtest.Server, req *tgtest.Request, answer func() error) error {
	count := f.requests.Add(1)
	if f.dropEvery > 0 && count%f.dropEvery == 0 {
		server.ForceDisconnect(req.Session)
		return nil
	}
	if f.flood.CompareAndSwap(true, false) {
		return server.SendErr(req, tgerr.New(420, "FLOOD_WAIT_1"))
	}
	go func() {
		time.Sleep(f.delay)
		_ = answer() // the connection may be gone by now
	}()
	return nil
}

func (f *fakeTelegram) engine(t testing.TB) *Engine {
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	f.parts = make(map[int][]byte)
	c := cluster.NewCluster(cluster.Options{Protocol: transport.Intermediate})
	c.Dispatch(2, "home").
		HandleFunc(tg.AuthImportBotAuthorizationRequestTypeID, func(server *tgtest.Server, req *tgtest.Request) error {
			return server.SendResult(req, &tg.AuthAuthorization{User: &tg.User{ID: 1, Self: true, Bot: true}})
		}).
		HandleFunc(tg.UploadGetFileRequestTypeID, func(server *tgtest.Server, req *tgtest.Request) error {
			var r tg.UploadGetFileRequest
			if err := r.Decode(req.Buf); err != nil {
				return err
			}
			return f.reply(server, req, func() error {
				if f.refuse > 0 && r.Offset == f.refuse && r.Limit == chunkSize {
					return server.SendErr(req, tgerr.New(-503, "Timeout"))
				}
				data := f.data[min(r.Offset, int64(len(f.data))):min(r.Offset+int64(r.Limit), int64(len(f.data)))]
				return server.SendResult(req, &tg.UploadFile{Type: &tg.StorageFileUnknown{}, Bytes: data})
			})
		}).
		HandleFunc(tg.UploadSaveBigFilePartRequestTypeID, func(server *tgtest.Server, req *tgtest.Request) error {
			var r tg.UploadSaveBigFilePartRequest
			if err := r.Decode(req.Buf); err != nil {
				return err
			}
			return f.reply(server, req, func() error {
				f.mu.Lock()
				f.parts[r.FilePart] = r.Bytes
				f.mu.Unlock()
				return server.SendBool(req, true)
			})
		})
	go func() { _ = c.Up(ctx) }()
	<-c.Ready()
	e := New(ctx)
	e.tune = func(options *telegram.Options) {
		options.PublicKeys, options.DCList, options.Resolver = c.Keys(), c.List(), c.Resolver()
	}
	return e
}

func (f *fakeTelegram) media(token string) MediaRange {
	return MediaRange{
		Credentials: Credentials{AppID: 1, AppHash: "hash", Token: token},
		DC:          2, Kind: "document", ID: 1, Size: int64(len(f.data)), End: int64(len(f.data)) - 1,
	}
}

func (f *fakeTelegram) download(t testing.TB, e *Engine, path string, bots ...string) {
	sources := make([]MediaRange, len(bots))
	for index, bot := range bots {
		sources[index] = f.media(bot)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	updates := &transferEvents{TransferEvents: ipc.Events(httptest.NewRecorder())}
	if err := e.downloadFile(ctx, path, sources, updates); err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if md5.Sum(got) != md5.Sum(f.data) {
		t.Fatal("downloaded file differs")
	}
}

func (f *fakeTelegram) upload(t testing.TB, e *Engine, path string) {
	auth := f.media("1:a").Credentials
	body, _ := json.Marshal(map[string]any{"app_id": auth.AppID, "app_hash": auth.AppHash, "token": auth.Token, "path": path})
	response := httptest.NewRecorder()
	e.Upload(response, httptest.NewRequest(http.MethodPost, "/", bytes.NewReader(body)))
	var got []byte
	f.mu.Lock()
	for part := range len(f.parts) {
		got = append(got, f.parts[part]...)
	}
	f.mu.Unlock()
	if md5.Sum(got) != md5.Sum(f.data) {
		t.Fatalf("uploaded file differs: %s", response.Body)
	}
}

func (f *fakeTelegram) stream(t testing.TB, e *Engine, start int64) {
	media := f.media("1:a")
	media.Start = start
	response := httptest.NewRecorder()
	if err := e.ServeRange(response, httptest.NewRequest(http.MethodGet, "/", nil), media); err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(response.Body.Bytes(), f.data[start:]) {
		t.Fatalf("streamed range differs: status %d, %d bytes", response.Code, response.Body.Len())
	}
}

func TestTransfersSurviveDropsAndFloods(t *testing.T) {
	f := &fakeTelegram{data: testPayload(24*chunkSize + 123), delay: 5 * time.Millisecond, dropEvery: 11}
	e := f.engine(t)
	dir := t.TempDir()
	f.flood.Store(true)
	f.download(t, e, filepath.Join(dir, "payload"), "1:a", "2:b")
	f.flood.Store(true)
	f.upload(t, e, filepath.Join(dir, "payload"))
	f.flood.Store(true)
	f.stream(t, e, chunkSize+77)
}

func TestDownloadReadsRefusedChunksInPieces(t *testing.T) {
	for _, size := range []int{4 * chunkSize, 3*chunkSize + pieceSize, 3*chunkSize + 77} {
		f := &fakeTelegram{data: testPayload(size), refuse: 3 * chunkSize}
		f.download(t, f.engine(t), filepath.Join(t.TempDir(), "payload"), "1:a", "2:b")
	}
}

func TestStreamsShareChunksAcrossBots(t *testing.T) {
	f := &fakeTelegram{data: testPayload(3 * chunkSize)}
	e := f.engine(t)
	f.stream(t, e, 0)
	f.dropEvery = 1 // Telegram answers nothing from here on
	media := f.media("2:b")
	response := httptest.NewRecorder()
	if err := e.ServeRange(response, httptest.NewRequest(http.MethodGet, "/", nil), media); err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(response.Body.Bytes(), f.data) {
		t.Fatalf("second bot did not reuse the chunks: status %d", response.Code)
	}
}

func TestWindowHalvesOncePerFloodAndRecovers(t *testing.T) {
	w := newWindow(8)
	started := time.Now()
	for range 8 {
		if err := w.acquire(t.Context()); err != nil {
			t.Fatal(err)
		}
	}
	time.Sleep(time.Millisecond)
	for range 8 {
		w.release(started, true, false)
	}
	if w.limit != 4 || len(w.tokens) != 4 {
		t.Fatalf("limit %d with %d tokens after one flood, want 4", w.limit, len(w.tokens))
	}
	for range 200 {
		_ = w.acquire(t.Context())
		w.release(time.Now(), false, true)
	}
	if w.limit != 8 || len(w.tokens) != 8 {
		t.Fatalf("limit %d with %d tokens after recovery, want 8", w.limit, len(w.tokens))
	}
}
