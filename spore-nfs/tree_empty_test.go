package main

import (
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"sync/atomic"
	"testing"
)

// emptyBackend answers 200 with no entries while empty is set, as a Mycelium
// that reports an empty library instead of 503 would.
func emptyBackend(t *testing.T, empty *atomic.Bool) {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if empty.Load() {
			fmt.Fprint(w, `{"entries":[]}`)
			return
		}
		fmt.Fprint(w, `{"entries":[{"token":"synthetic-a","path":"series/Show/Season 01/Show S01E01.mkv","cached":true,"size":1048576}]}`)
	}))
	oldBase, oldRoot, oldFSH := myceliumBase, stubRoot, fshRoot
	myceliumBase, stubRoot, fshRoot = server.URL, t.TempDir(), t.TempDir()
	t.Cleanup(func() {
		server.Close()
		myceliumBase, stubRoot, fshRoot = oldBase, oldRoot, oldFSH
	})
}

func TestColdEmptyAnswerDoesNotEndInitializing(t *testing.T) {
	var empty atomic.Bool
	empty.Store(true)
	emptyBackend(t, &empty)
	tr := newTree()
	if err := tr.refreshWithContext(t.Context(), false); !errors.Is(err, errTreeEmpty) {
		t.Fatalf("cold empty answer = %v", err)
	}
	if tr.loaded() {
		t.Fatal("an empty answer counted as a loaded tree")
	}
	fs := &sporeFS{tree: tr}
	if _, err := fs.Stat("series"); err == nil || os.IsNotExist(err) || !errors.Is(err, errTreeInitializing) {
		t.Fatalf("Stat(series) after a cold empty answer = %v", err)
	}
	if entries, err := fs.ReadDir(""); err == nil || os.IsNotExist(err) || entries != nil {
		t.Fatalf("root listing after a cold empty answer = %v %v", entries, err)
	}
	empty.Store(false)
	if info, err := fs.Stat("series"); err != nil || !info.IsDir() {
		t.Fatalf("populated answer did not publish series: %v %v", info, err)
	}
}

func TestEmptyAnswerNeverReplacesPopulatedTree(t *testing.T) {
	var empty atomic.Bool
	emptyBackend(t, &empty)
	tr := newTree()
	if err := tr.refreshWithContext(t.Context(), false); err != nil || !tr.loaded() {
		t.Fatalf("populated load = %v", err)
	}
	tr.mu.RLock()
	generation := tr.generation
	tr.mu.RUnlock()
	empty.Store(true)
	if err := tr.refreshWithContext(t.Context(), false); !errors.Is(err, errTreeEmpty) {
		t.Fatalf("empty replacement = %v", err)
	}
	tr.mu.RLock()
	after := tr.generation
	tr.mu.RUnlock()
	if after != generation {
		t.Fatalf("generation moved on a refused empty answer: %d -> %d", generation, after)
	}
	fs := &sporeFS{tree: tr}
	if info, err := fs.Stat("series/Show/Season 01/Show S01E01.mkv"); err != nil || info.Size() != 1048576 {
		t.Fatalf("empty answer withdrew a published file: %v %v", info, err)
	}
	if entries, err := fs.ReadDir(""); err != nil || len(entries) != 1 {
		t.Fatalf("root listing after a refused empty answer = %v %v", entries, err)
	}
}
