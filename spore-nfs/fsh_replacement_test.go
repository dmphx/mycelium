package main

import (
	"encoding/binary"
	"os"
	"testing"
	"time"
)

func publishReplacementFsh(t *testing.T, token string, cdnSize uint64, body string) {
	t.Helper()
	raw := make([]byte, 32)
	binary.BigEndian.PutUint64(raw[0:8], 2)
	binary.BigEndian.PutUint64(raw[8:16], uint64(len(body)-2))
	binary.BigEndian.PutUint64(raw[16:24], cdnSize)
	raw = append(raw, []byte(body)...)
	tmp := fshPath(token) + ".new"
	if err := os.WriteFile(tmp, raw, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(tmp, fshPath(token)); err != nil {
		t.Fatal(err)
	}
}

func TestFshReplacementRefreshesPositiveSizeAndHeader(t *testing.T) {
	maintenanceFixture(t)
	publishReplacementFsh(t, "fixture", 524288, "old-header")
	old := fshMetaFor("fixture")
	if !old.ok || old.cdnSize != 524288 {
		t.Fatal(old)
	}
	// Same length and timestamp, different inode: mtime alone cannot prove it.
	stamp := time.Now().Add(-time.Minute)
	if err := os.Chtimes(fshPath("fixture"), stamp, stamp); err != nil {
		t.Fatal(err)
	}
	old = fshMetaFor("fixture")
	publishReplacementFsh(t, "fixture", 131072, "new-header")
	if err := os.Chtimes(fshPath("fixture"), stamp, stamp); err != nil {
		t.Fatal(err)
	}
	current := fshMetaFor("fixture")
	if current.cdnSize != 131072 {
		t.Fatalf("retained old size: %+v", current)
	}
	got, err := fshHeaderRead("fixture", current, 0, 10)
	if err != nil || string(got) != "new-header" {
		t.Fatalf("%q %v", got, err)
	}
	if _, err := fshHeaderRead("fixture", old, 0, 10); err == nil {
		t.Fatal("old preamble admitted against a replacement file")
	}
	if err := os.Remove(fshPath("fixture")); err != nil {
		t.Fatal(err)
	}
	if m := fshMetaFor("fixture"); m.ok || m.cdnSize != 0 {
		t.Fatalf("retired size survived: %+v", m)
	}
}

func TestFshMissAndInPlaceChangeRequalify(t *testing.T) {
	maintenanceFixture(t)
	if fshMetaFor("fixture").ok {
		t.Fatal("unexpected hit")
	}
	publishReplacementFsh(t, "fixture", 524288, "old-header")
	old := fshMetaFor("fixture")
	if !old.ok {
		t.Fatal("negative cache hid newly published file")
	}
	before, err := os.Stat(fshPath("fixture"))
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(fshPath("fixture"))
	if err != nil {
		t.Fatal(err)
	}
	binary.BigEndian.PutUint64(data[16:24], 131072)
	if err := os.WriteFile(fshPath("fixture"), data, 0600); err != nil {
		t.Fatal(err)
	}
	stamp := before.ModTime().Add(time.Second)
	if err := os.Chtimes(fshPath("fixture"), stamp, stamp); err != nil {
		t.Fatal(err)
	}
	if m := fshMetaFor("fixture"); m.cdnSize != 131072 {
		t.Fatal(m)
	}
}
