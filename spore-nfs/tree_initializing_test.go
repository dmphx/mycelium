package main

import (
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"sync/atomic"
	"testing"

	nfs "github.com/willscott/go-nfs"
	nfsc "github.com/willscott/go-nfs-client/nfs"
	rpc "github.com/willscott/go-nfs-client/nfs/rpc"
	nfshelper "github.com/willscott/go-nfs/helpers"
)

// initializingBackend answers 503 until ready, like Mycelium while its cached
// status map is still being built after a restart.
func initializingBackend(t *testing.T, ready *atomic.Bool) {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !ready.Load() {
			w.Header().Set("Retry-After", "10")
			w.WriteHeader(http.StatusServiceUnavailable)
			fmt.Fprint(w, `{"error":"Cache status is initializing"}`)
			return
		}
		fmt.Fprint(w, `{"entries":[{"token":"synthetic-a","path":"series/Show/Season 01/Show S01E01.mkv","cached":true,"size":1048576},{"token":"synthetic-b","path":"movies/Film/Film.mkv","cached":true,"size":2097152}]}`)
	}))
	oldBase, oldRoot, oldFSH := myceliumBase, stubRoot, fshRoot
	myceliumBase, stubRoot, fshRoot = server.URL, t.TempDir(), t.TempDir()
	t.Cleanup(func() {
		server.Close()
		myceliumBase, stubRoot, fshRoot = oldBase, oldRoot, oldFSH
	})
}

func TestInitializingFilesystemNeverReportsNotExist(t *testing.T) {
	var ready atomic.Bool
	initializingBackend(t, &ready)
	tr := newTree()
	tr.refresh()
	fs := &sporeFS{tree: tr}
	if info, err := fs.Stat(""); err != nil || !info.IsDir() {
		t.Fatalf("export root must exist while initializing: %v %v", info, err)
	}
	for _, name := range []string{"series", "movies", "series/Show/Season 01/Show S01E01.mkv", "movies/Film/Film.minfo", "never-present"} {
		if _, err := fs.Stat(name); err == nil || os.IsNotExist(err) || !errors.Is(err, errTreeInitializing) {
			t.Fatalf("Stat(%q) while initializing = %v", name, err)
		}
		if _, err := fs.Lstat(name); err == nil || os.IsNotExist(err) {
			t.Fatalf("Lstat(%q) while initializing = %v", name, err)
		}
		if _, err := fs.Open(name); err == nil || os.IsNotExist(err) || !errors.Is(err, errTreeInitializing) {
			t.Fatalf("Open(%q) while initializing = %v", name, err)
		}
	}
	for _, dir := range []string{"", "series"} {
		if entries, err := fs.ReadDir(dir); err == nil || os.IsNotExist(err) || entries != nil {
			t.Fatalf("ReadDir(%q) while initializing = %v %v", dir, entries, err)
		}
	}
	ready.Store(true)
	if info, err := fs.Stat("series"); err != nil || !info.IsDir() {
		t.Fatalf("loaded tree did not publish series: %v %v", info, err)
	}
	if entries, err := fs.ReadDir(""); err != nil || len(entries) != 2 {
		t.Fatalf("loaded root listing = %v %v", entries, err)
	}
	// Once a tree is installed, a missing name is a definite absence again.
	if _, err := fs.Stat("never-present"); !os.IsNotExist(err) {
		t.Fatalf("absent name after load = %v", err)
	}
	// A later backend failure keeps the last tree rather than reverting.
	ready.Store(false)
	tr.refresh()
	if info, err := fs.Stat("movies"); err != nil || !info.IsDir() {
		t.Fatalf("later failure withdrew the published tree: %v %v", info, err)
	}
}

func nfsErrorNumber(t *testing.T, err error) uint32 {
	t.Helper()
	var status *nfsc.Error
	if !errors.As(err, &status) {
		t.Fatalf("expected an NFS status, got %T %v", err, err)
	}
	return status.ErrorNum
}

func TestInitializingExportAnswersIOAndNeverNoEntOverNFS(t *testing.T) {
	var ready atomic.Bool
	initializingBackend(t, &ready)
	tr := newTree()
	tr.refresh()
	fs := &sporeFS{tree: tr}
	handler := newStableHandler(nfshelper.NewNullAuthHandler(fs), fs)
	handler.syncFromTree(tr)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	go func() { _ = nfs.Serve(listener, handler) }()

	client, err := rpc.DialTCP("tcp", listener.Addr().String(), false)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	var mounter nfsc.Mount
	mounter.Client = client
	// The mount itself succeeds: a client that starts during the window must
	// not need a second start once the tree arrives.
	target, err := mounter.Mount("/", rpc.AuthNull)
	if err != nil {
		t.Fatalf("mount while initializing: %v", err)
	}
	defer func() { _ = mounter.Unmount() }()

	for _, name := range []string{"/series", "/movies", "/never-present"} {
		_, _, err := target.Lookup(name, false)
		if err == nil || os.IsNotExist(err) {
			t.Fatalf("LOOKUP %s while initializing = %v", name, err)
		}
		if got := nfsErrorNumber(t, err); got != nfsc.NFS3ErrIO {
			t.Fatalf("LOOKUP %s while initializing = status %d, want NFS3ERR_IO", name, got)
		}
	}
	if entries, err := target.ReadDirPlus("/"); err == nil || os.IsNotExist(err) {
		t.Fatalf("READDIRPLUS / while initializing = %v %v", entries, err)
	} else if got := nfsErrorNumber(t, err); got != nfsc.NFS3ErrIO {
		t.Fatalf("READDIRPLUS / while initializing = status %d, want NFS3ERR_IO", got)
	}

	ready.Store(true)
	tr.refresh()
	handler.syncFromTree(tr)
	for _, name := range []string{"/series", "/movies", "/series/Show/Season 01/Show S01E01.mkv"} {
		if _, _, err := target.Lookup(name, false); err != nil {
			t.Fatalf("LOOKUP %s after load: %v", name, err)
		}
	}
	entries, err := target.ReadDirPlus("/")
	if err != nil {
		t.Fatalf("READDIRPLUS / after load: %v", err)
	}
	names := map[string]bool{}
	for _, entry := range entries {
		names[entry.FileName] = true
	}
	if !names["series"] || !names["movies"] {
		t.Fatalf("root listing after load = %v", names)
	}
	if _, _, err := target.Lookup("/never-present", false); !os.IsNotExist(err) {
		t.Fatalf("absent name after load = %v", err)
	}
}
