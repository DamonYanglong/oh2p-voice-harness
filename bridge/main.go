// speech-bridge v2: a nonblocking event loop owns all conversation state.
package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"math"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

const (
	upRegister       = 0
	upPrepare        = 1
	upCancel         = 2
	upTrans          = 3
	upEnd            = 4
	downRegResp      = 0
	downPrepareResp  = 1
	downStopCapture  = 2
	downExpectSpeech = 3
	downDialogFinish = 5
	downEnableWake   = 9
	frameMagic       = 0x53504231
	maxFrame         = 65536
)

var sockPath = flag.String("sock", "/tmp/mico_aivs_lab/usock/speech.usock", "Unix speech socket")
var tcpAddr = flag.String("tcp", ":9936", "TCP listen address")
var playbackDevice = flag.String("playback-device", "plug:Playback", "ALSA playback PCM")
var idleWait = flag.Duration("idle-timeout", 12*time.Second, "silence before speech")
var processWait = flag.Duration("response-timeout", 120*time.Second, "backend response deadline")
var vadLevel = flag.Float64("vad-rms", 400, "PCM speech threshold")

type event struct {
	kind   string
	c      *client
	packet []byte
	from   *net.UnixAddr
	f      frame
	p      *playback
	err    error
	turn   uint64
}
type turn struct {
	id                                             uint64
	dialog, phase                                  string
	started, timeLimit, lastLoud, stopAt, followAt time.Time
	packets, bytes, voicedBytes                    int
	hasSpeech                                      bool
}
type bridge struct {
	events                         chan event
	conn                           *net.UnixConn
	peer                           *net.UnixAddr
	clients                        map[*client]bool
	controller                     *client
	epoch                          string
	nextID, chatCount, dialogCount uint64
	current                        *turn
	player                         *playback
}

func newBridge(conn *net.UnixConn) *bridge {
	p := make([]byte, 12)
	if _, err := rand.Read(p); err != nil {
		panic(err)
	}
	return &bridge{conn: conn, events: make(chan event, 512), clients: make(map[*client]bool), epoch: hex.EncodeToString(p)}
}
func (b *bridge) emit(name string, id uint64, fields map[string]any) {
	if fields == nil {
		fields = map[string]any{}
	}
	fields["event"], fields["turn"], fields["epoch"], fields["ts"] = name, id, b.epoch, time.Now().Format(time.RFC3339Nano)
	data, _ := json.Marshal(fields)
	b.broadcast(frame{kind: 1, turn: id, data: data})
	log.Printf("event=%s turn=%d %s", name, id, data)
}
func (b *bridge) broadcast(f frame) {
	for c := range b.clients {
		if !c.enqueue(f) {
			c.close()
		}
	}
}
func (b *bridge) down(kind uint64, dialog string, field uint64, body []byte) {
	if b.peer == nil {
		return
	}
	b.conn.SetWriteDeadline(time.Now().Add(200 * time.Millisecond))
	if _, err := b.conn.WriteToUnix(downwardMessage(kind, dialog, field, body), b.peer); err != nil {
		log.Printf("speech send: %v", err)
	}
}
func (b *bridge) cancelPlayer() {
	if b.player != nil {
		b.player.cancel()
		b.player = nil
	}
}
func (b *bridge) finish(cont bool, reason string) {
	t := b.current
	if t == nil {
		return
	}
	b.cancelPlayer()
	if t.phase == "capturing" {
		b.down(downStopCapture, t.dialog, 0, nil)
	}
	if cont {
		b.down(downExpectSpeech, t.dialog, 4, varintField(2, 0))
	}
	body := varintField(1, 0)
	for _, v := range []struct {
		n   uint64
		yes bool
	}{{2, cont}, {3, cont}, {4, !cont}} {
		x := uint64(0)
		if v.yes {
			x = 1
		}
		body = append(body, varintField(v.n, x)...)
	}
	body = append(body, varintField(5, b.chatCount)...)
	body = append(body, varintField(6, b.dialogCount)...)
	b.down(downDialogFinish, t.dialog, 6, body)
	b.emit("finished", t.id, map[string]any{"continue": cont, "reason": reason})
	if cont {
		t.phase = "followup"
		t.followAt = time.Now().Add(150 * time.Millisecond)
		t.timeLimit = time.Now().Add(6 * time.Second)
	} else {
		b.down(downEnableWake, "", 0, nil)
		b.current = nil
	}
}
func (b *bridge) invalidate(reason string) {
	if b.current != nil {
		b.emit("cancel", b.current.id, map[string]any{"reason": reason})
	}
	b.cancelPlayer()
	b.current = nil
}
func (b *bridge) speech(packet []byte, from *net.UnixAddr) {
	outer, err := parseFields(packet)
	if err != nil {
		return
	}
	st, ok := findVarint(outer, 1)
	if !ok || st != 0 {
		return
	}
	raw, ok := findBytes(outer, 2)
	if !ok {
		return
	}
	in, err := parseFields(raw)
	if err != nil {
		return
	}
	kind, ok := findVarint(in, 1)
	if !ok {
		return
	}
	if kind != upRegister && (b.peer == nil || from.String() != b.peer.String()) {
		return
	}
	now := time.Now()
	switch kind {
	case upRegister:
		vendor, codec := "unknown", ""
		if body, ok := findBytes(in, 2); ok {
			fields, _ := parseFields(body)
			v, _ := findBytes(fields, 1)
			c, _ := findBytes(fields, 2)
			vendor, codec = string(v), strings.ToLower(string(c))
		}
		if codec != "" && codec != "pcm" && codec != "pcm16" && codec != "s16le" {
			b.emit("codec_error", 0, map[string]any{"codec": codec})
			return
		}
		b.invalidate("frontend_registered")
		b.peer = from
		b.chatCount, b.dialogCount = 0, 0
		b.down(downRegResp, "", 0, nil)
		b.down(downEnableWake, "", 0, nil)
		b.emit("registered", 0, map[string]any{"vendor": vendor, "codec": codec, "sample_rate": 16000, "channels": 1, "format": "s16le"})
	case upPrepare:
		act, mode := uint64(0), uint64(0)
		if body, ok := findBytes(in, 3); ok {
			fields, _ := parseFields(body)
			act, _ = findVarint(fields, 1)
			mode, _ = findVarint(fields, 2)
		}
		b.invalidate("superseded")
		b.nextID++
		if act == 0 {
			b.chatCount = 1
			b.dialogCount++
		} else {
			b.chatCount++
		}
		id := make([]byte, 16)
		rand.Read(id)
		t := &turn{id: b.nextID, dialog: hex.EncodeToString(id), phase: "capturing", started: now, lastLoud: now, timeLimit: now.Add(*idleWait)}
		b.current = t
		b.down(downPrepareResp, t.dialog, 3, varintField(1, 1))
		b.emit("prepare", t.id, map[string]any{"activation": act, "interaction_mode": mode, "sample_rate": 16000, "channels": 1, "format": "s16le"})
		if b.controller == nil {
			b.finish(false, "no_controller")
		}
	case upTrans:
		t := b.current
		if t == nil || t.phase != "capturing" {
			return
		}
		body, ok := findBytes(in, 4)
		if !ok {
			return
		}
		fields, err := parseFields(body)
		if err != nil {
			return
		}
		typ, _ := findVarint(fields, 1)
		data, _ := findBytes(fields, 2)
		if typ != 2 || len(data) == 0 {
			return
		}
		if len(data)%2 != 0 {
			b.finish(false, "unaligned_pcm")
			return
		}
		t.packets++
		t.bytes += len(data)
		b.broadcast(frame{kind: 2, turn: t.id, data: append([]byte(nil), data...)})
		if t.packets == 1 || t.packets%100 == 0 {
			log.Printf("audio turn=%d packets=%d bytes=%d rms=%.0f", t.id, t.packets, t.bytes, rms16(data))
		}
		if rms16(data) > *vadLevel {
			t.lastLoud = now
			t.voicedBytes += len(data)
			if t.voicedBytes >= 6400 {
				t.hasSpeech = true
				t.timeLimit = t.started.Add(30 * time.Second)
			}
		}
		if t.hasSpeech && now.Sub(t.lastLoud) > 1200*time.Millisecond && t.stopAt.IsZero() {
			b.stopCapture("silence")
		}
	case upEnd:
		t := b.current
		if t == nil || t.phase != "capturing" {
			return
		}
		t.phase = "processing"
		t.timeLimit = now.Add(*processWait)
		b.emit("end", t.id, map[string]any{"bytes": t.bytes, "packets": t.packets, "speech": t.hasSpeech})
		if t.bytes < 9600 || !t.hasSpeech {
			b.finish(false, "no_speech")
		}
	case upCancel:
		if b.current != nil {
			b.emit("cancel", b.current.id, map[string]any{"reason": "frontend_cancel"})
			b.finish(false, "frontend_cancel")
		}
	}
}
func (b *bridge) stopCapture(reason string) {
	t := b.current
	if t == nil || !t.stopAt.IsZero() {
		return
	}
	t.stopAt = time.Now()
	b.down(downStopCapture, t.dialog, 0, nil)
	b.emit("capture_stopping", t.id, map[string]any{"reason": reason})
}

type control struct {
	Op       string `json:"op"`
	Epoch    string `json:"epoch"`
	Role     string `json:"role"`
	Version  int    `json:"version"`
	Continue bool   `json:"continue"`
	Reason   string `json:"reason"`
}

func (b *bridge) handleFrame(c *client, f frame) {
	var ctl control
	if f.kind == 4 {
		if json.Unmarshal(f.data, &ctl) != nil {
			return
		}
		if ctl.Op == "hello" {
			if ctl.Version != 2 || ctl.Role != "controller" || b.controller != nil && b.controller != c {
				c.close()
				return
			}
			b.controller = c
			data, _ := json.Marshal(map[string]any{"event": "welcome", "protocol": 2, "epoch": b.epoch, "sample_rate": 16000, "channels": 1, "format": "s16le"})
			c.enqueue(frame{kind: 1, data: data})
			return
		}
	}
	if c != b.controller {
		return
	}
	if f.kind == 4 && ctl.Op == "ping" {
		return
	}
	t := b.current
	if t == nil || f.turn != t.id {
		log.Printf("ignored stale frame turn=%d", f.turn)
		return
	}
	if f.kind == 3 {
		if t.phase != "playing" || b.player == nil || len(f.data)%2 != 0 {
			return
		}
		if !b.player.append(f.data) {
			b.emit("playback_error", t.id, map[string]any{"reason": "playback_queue_full"})
			b.finish(false, "playback_queue_full")
		}
		return
	}
	if f.kind != 4 || ctl.Epoch != b.epoch {
		return
	}
	switch ctl.Op {
	case "play_start":
		if t.phase != "processing" {
			return
		}
		p, err := newPlayback(t.id, *playbackDevice, b.events)
		if err != nil {
			b.emit("playback_error", t.id, map[string]any{"reason": err.Error()})
			b.finish(false, "player_failed")
			return
		}
		b.player = p
		t.phase = "playing"
		t.timeLimit = time.Now().Add(90 * time.Second)
		b.emit("playback_started", t.id, nil)
	case "play_end":
		if t.phase == "playing" && b.player != nil {
			b.player.end()
		}
	case "cancel":
		b.emit("cancel", t.id, map[string]any{"reason": ctl.Reason})
		b.finish(false, "backend_cancel")
	case "finish":
		if t.phase == "processing" || t.phase == "await_finish" {
			b.finish(ctl.Continue, ctl.Reason)
		}
	}
}
func (b *bridge) tick(now time.Time) {
	t := b.current
	if t == nil {
		return
	}
	if t.phase == "capturing" {
		if !t.stopAt.IsZero() && now.Sub(t.stopAt) > 2*time.Second {
			b.finish(false, "capture_stop_timeout")
			return
		}
		if now.After(t.timeLimit) {
			b.stopCapture("capture_timeout")
		}
	} else if t.phase == "followup" {
		if !t.followAt.IsZero() && now.After(t.followAt) {
			t.followAt = time.Time{}
			id := t.id
			go func() {
				ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
				defer cancel()
				out, err := exec.CommandContext(ctx, "ubus", "-t", "1", "-S", "call", "pnshelper", "event_notify", `{"src":1,"event":0}`).CombinedOutput()
				if err == nil {
					var v struct {
						Code *int `json:"code"`
					}
					if json.Unmarshal(out, &v) != nil || v.Code == nil || *v.Code != 0 {
						err = fmt.Errorf("pnshelper: %s", out)
					}
				}
				b.events <- event{kind: "followup", turn: id, err: err}
			}()
		}
		if now.After(t.timeLimit) {
			b.finish(false, "followup_timeout")
		}
	} else if now.After(t.timeLimit) {
		b.emit("cancel", t.id, map[string]any{"reason": "turn_timeout"})
		b.finish(false, "turn_timeout")
	}
}
func (b *bridge) handle(e event) {
	switch e.kind {
	case "packet":
		b.speech(e.packet, e.from)
	case "connect":
		b.clients[e.c] = true
	case "disconnect":
		delete(b.clients, e.c)
		if b.controller == e.c {
			b.controller = nil
			b.finish(false, "controller_disconnected")
		}
	case "frame":
		b.handleFrame(e.c, e.f)
	case "playback_done":
		if b.player != e.p || b.current == nil || b.current.id != e.turn {
			return
		}
		b.player = nil
		if e.err != nil {
			b.emit("playback_error", e.turn, map[string]any{"reason": e.err.Error()})
			b.finish(false, "player_failed")
		} else {
			b.current.phase = "await_finish"
			b.current.timeLimit = time.Now().Add(10 * time.Second)
			b.emit("playback_done", e.turn, nil)
		}
	case "followup":
		if b.current == nil || b.current.id != e.turn || b.current.phase != "followup" {
			return
		}
		if e.err != nil {
			b.finish(false, "followup_failed")
		} else {
			b.emit("followup_requested", e.turn, nil)
		}
	}
}
func rms16(p []byte) float64 {
	if len(p) < 2 {
		return 0
	}
	sum := float64(0)
	for i := 0; i+1 < len(p); i += 2 {
		v := float64(int16(uint16(p[i]) | uint16(p[i+1])<<8))
		sum += v * v
	}
	return math.Sqrt(sum / float64(len(p)/2))
}
func main() {
	flag.Parse()
	log.SetFlags(log.Ldate | log.Ltime | log.Lmicroseconds)
	os.MkdirAll(filepath.Dir(*sockPath), 0755)
	// The launcher removes the stopped service's socket; never unlink a live endpoint here.
	conn, err := net.ListenUnixgram("unixgram", &net.UnixAddr{Name: *sockPath, Net: "unixgram"})
	if err != nil {
		log.Fatal(err)
	}
	defer conn.Close()
	os.Chmod(*sockPath, 0660)
	ln, err := net.Listen("tcp", *tcpAddr)
	if err != nil {
		log.Fatal(err)
	}
	defer ln.Close()
	b := newBridge(conn)
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			startClient(c, b.events)
		}
	}()
	go func() {
		buf := make([]byte, 256*1024)
		for {
			n, from, err := conn.ReadFromUnix(buf)
			if err != nil {
				return
			}
			b.events <- event{kind: "packet", packet: append([]byte(nil), buf[:n]...), from: from}
		}
	}()
	signals := make(chan os.Signal, 1)
	signal.Notify(signals, syscall.SIGINT, syscall.SIGTERM)
	ticker := time.NewTicker(100 * time.Millisecond)
	defer ticker.Stop()
	log.Printf("speech-bridge v2 ready socket=%s tcp=%s epoch=%s", *sockPath, *tcpAddr, b.epoch)
	for {
		select {
		case e := <-b.events:
			b.handle(e)
		case now := <-ticker.C:
			b.tick(now)
		case <-signals:
			b.finish(false, "shutdown")
			for c := range b.clients {
				c.close()
			}
			return
		}
	}
}
