package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func setupBridge(t *testing.T) (*bridge, *net.UnixAddr) {
	t.Helper()
	dir := t.TempDir()
	server, err := net.ListenUnixgram("unixgram", &net.UnixAddr{Name: filepath.Join(dir, "server"), Net: "unixgram"})
	if err != nil {
		t.Fatal(err)
	}
	peer, err := net.ListenUnixgram("unixgram", &net.UnixAddr{Name: filepath.Join(dir, "peer"), Net: "unixgram"})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { server.Close(); peer.Close() })
	b := newBridge(server)
	a, z := net.Pipe()
	t.Cleanup(func() { a.Close(); z.Close() })
	c := &client{conn: a, out: make(chan frame, 128), done: make(chan struct{})}
	b.clients[c] = true
	b.controller = c
	from := peer.LocalAddr().(*net.UnixAddr)
	b.speech(upward(upRegister, 2, append(bytesField(1, []byte("xiaomi")), bytesField(2, []byte("pcm16"))...)), from)
	return b, from
}
func upward(kind, field uint64, body []byte) []byte {
	p := varintField(1, kind)
	if field > 0 {
		p = append(p, bytesField(field, body)...)
	}
	return append(varintField(1, 0), bytesField(2, p)...)
}
func prepare(b *bridge, p *net.UnixAddr) { b.speech(upward(upPrepare, 3, varintField(1, 0)), p) }
func TestCancelDoesNotBlockNewWakeup(t *testing.T) {
	b, p := setupBridge(t)
	prepare(b, p)
	old := b.current.id
	b.speech(upward(upCancel, 0, nil), p)
	if b.current != nil {
		t.Fatal("cancel must return to idle immediately")
	}
	prepare(b, p)
	if b.current == nil || b.current.id <= old {
		t.Fatal("new wakeup was not accepted")
	}
}
func TestProcessingDoesNotBlockNewWakeup(t *testing.T) {
	b, p := setupBridge(t)
	prepare(b, p)
	old := b.current.id
	b.current.bytes = 32000
	b.current.hasSpeech = true
	b.speech(upward(upEnd, 0, nil), p)
	if b.current.phase != "processing" {
		t.Fatal("expected processing")
	}
	prepare(b, p)
	if b.current.id <= old || b.current.phase != "capturing" {
		t.Fatal("new prepare blocked by backend work")
	}
}
func TestStaleControlCannotFinishCurrentTurn(t *testing.T) {
	b, p := setupBridge(t)
	prepare(b, p)
	b.current.phase = "processing"
	id := b.current.id
	payload, _ := json.Marshal(control{Op: "finish", Epoch: b.epoch})
	b.handleFrame(b.controller, frame{kind: 4, turn: id + 99, data: payload})
	if b.current == nil {
		t.Fatal("accepted wrong turn")
	}
	payload, _ = json.Marshal(control{Op: "finish", Epoch: "previous-process"})
	b.handleFrame(b.controller, frame{kind: 4, turn: id, data: payload})
	if b.current == nil {
		t.Fatal("accepted wrong epoch")
	}
	payload, _ = json.Marshal(control{Op: "finish", Epoch: b.epoch})
	b.handleFrame(b.controller, frame{kind: 4, turn: id, data: payload})
	if b.current != nil {
		t.Fatal("valid completion rejected")
	}
}
func TestFinishCannotOvertakePlayback(t *testing.T) {
	b, p := setupBridge(t)
	prepare(b, p)
	b.current.phase = "playing"
	payload, _ := json.Marshal(control{Op: "finish", Epoch: b.epoch, Continue: true})
	b.handleFrame(b.controller, frame{kind: 4, turn: b.current.id, data: payload})
	if b.current.phase != "playing" {
		t.Fatal("continued before actual playback completed")
	}
}
func TestUnsupportedCodecRejected(t *testing.T) {
	b, p := setupBridge(t)
	b.peer = nil
	b.speech(upward(upRegister, 2, bytesField(2, []byte("opus32"))), p)
	if b.peer != nil {
		t.Fatal("accepted compressed audio as PCM")
	}
}
func TestRMSAndFrameBounds(t *testing.T) {
	p := make([]byte, 800)
	for i := 0; i < len(p); i += 2 {
		binary.LittleEndian.PutUint16(p[i:], 900)
	}
	if rms16(p) != 900 {
		t.Fatal("incorrect RMS", rms16(p))
	}
	h := make([]byte, 17)
	binary.BigEndian.PutUint32(h, frameMagic)
	binary.BigEndian.PutUint32(h[13:], maxFrame+1)
	if _, err := readFrame(bytes.NewReader(h)); err == nil {
		t.Fatal("oversized frame accepted")
	}
}
func TestPlaybackAcknowledgementFollowsEOFAndProcessExit(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "aplay"), []byte("#!/bin/sh\ncat >/dev/null\nsleep 0.15\n"), 0755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+":"+os.Getenv("PATH"))
	events := make(chan event, 8)
	p, err := newPlayback(9, "test", events)
	if err != nil {
		t.Fatal(err)
	}
	defer p.cancel()
	if !p.append(make([]byte, 1920)) {
		t.Fatal("append failed")
	}
	select {
	case <-events:
		t.Fatal("acknowledged before EOF")
	case <-time.After(40 * time.Millisecond):
	}
	at := time.Now()
	p.end()
	select {
	case e := <-events:
		if e.err != nil || e.turn != 9 || time.Since(at) < 100*time.Millisecond {
			t.Fatal("did not wait for playback process", e.err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("playback completion missing")
	}
}
