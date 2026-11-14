package main

import (
	"context"
	"io"
	"os"
	"os/exec"
	"sync"
)

// EOF closes the reply; aplay drains ALSA before its successful exit is acknowledged.
type playback struct {
	chunks  chan []byte
	ctx     context.Context
	stop    context.CancelFunc
	endOnce sync.Once
	ended   bool
}

func newPlayback(id uint64, device string, events chan event) (*playback, error) {
	ctx, cancel := context.WithCancel(context.Background())
	p := &playback{chunks: make(chan []byte, 32), ctx: ctx, stop: cancel}
	cmd := exec.CommandContext(ctx, "aplay", "-q", "-D", device, "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1")
	cmd.Stderr = os.Stderr
	stdin, err := cmd.StdinPipe()
	if err != nil {
		cancel()
		return nil, err
	}
	if err = cmd.Start(); err != nil {
		stdin.Close()
		cancel()
		return nil, err
	}
	go func() {
		var writeErr error
	loop:
		for {
			select {
			case <-ctx.Done():
				break loop
			case data, ok := <-p.chunks:
				if !ok {
					break loop
				}
				for len(data) > 0 {
					n, err := stdin.Write(data)
					if err != nil {
						writeErr = err
						break loop
					}
					if n == 0 {
						writeErr = io.ErrShortWrite
						break loop
					}
					data = data[n:]
				}
			}
		}
		stdin.Close()
		if writeErr != nil {
			cancel()
		}
		err := cmd.Wait()
		cancel()
		if writeErr != nil {
			err = writeErr
		}
		events <- event{kind: "playback_done", p: p, turn: id, err: err}
	}()
	return p, nil
}
func (p *playback) append(data []byte) bool {
	if p.ended {
		return false
	}
	select {
	case <-p.ctx.Done():
		return false
	default:
	}
	select {
	case p.chunks <- append([]byte(nil), data...):
		return true
	default:
		return false
	}
}
func (p *playback) end()    { p.ended = true; p.endOnce.Do(func() { close(p.chunks) }) }
func (p *playback) cancel() { p.stop() }
