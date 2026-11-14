package main

import (
	"encoding/binary"
	"fmt"
	"io"
	"net"
	"sync"
	"time"
)

type frame struct {
	kind byte
	turn uint64
	data []byte
}

func (f frame) bytes() []byte {
	b := make([]byte, 17+len(f.data))
	binary.BigEndian.PutUint32(b, frameMagic)
	b[4] = f.kind
	binary.BigEndian.PutUint64(b[5:13], f.turn)
	binary.BigEndian.PutUint32(b[13:17], uint32(len(f.data)))
	copy(b[17:], f.data)
	return b
}
func readFrame(r io.Reader) (frame, error) {
	var f frame
	h := make([]byte, 17)
	if _, err := io.ReadFull(r, h); err != nil {
		return f, err
	}
	if binary.BigEndian.Uint32(h) != frameMagic {
		return f, fmt.Errorf("bad frame magic")
	}
	n := binary.BigEndian.Uint32(h[13:17])
	if n > maxFrame {
		return f, fmt.Errorf("frame too large: %d", n)
	}
	f.kind, f.turn, f.data = h[4], binary.BigEndian.Uint64(h[5:13]), make([]byte, n)
	_, err := io.ReadFull(r, f.data)
	return f, err
}

type client struct {
	conn net.Conn
	out  chan frame
	done chan struct{}
	once sync.Once
}

func (c *client) close() { c.once.Do(func() { close(c.done); c.conn.Close() }) }
func (c *client) enqueue(f frame) bool {
	select {
	case <-c.done:
		return false
	default:
	}
	select {
	case c.out <- f:
		return true
	default:
		return false
	}
}
func startClient(conn net.Conn, events chan event) {
	c := &client{conn: conn, out: make(chan frame, 128), done: make(chan struct{})}
	events <- event{kind: "connect", c: c}
	go func() {
		defer c.close()
		for {
			select {
			case <-c.done:
				return
			case f := <-c.out:
				conn.SetWriteDeadline(time.Now().Add(2 * time.Second))
				p := f.bytes()
				for len(p) > 0 {
					n, err := conn.Write(p)
					if err != nil || n == 0 {
						return
					}
					p = p[n:]
				}
			}
		}
	}()
	go func() {
		defer func() { c.close(); events <- event{kind: "disconnect", c: c} }()
		for {
			f, err := readFrame(conn)
			if err != nil {
				return
			}
			events <- event{kind: "frame", c: c, f: f}
		}
	}()
}
func appendVarint(dst []byte, v uint64) []byte {
	for v >= 128 {
		dst = append(dst, byte(v)|128)
		v >>= 7
	}
	return append(dst, byte(v))
}
func varintField(n, v uint64) []byte { return appendVarint(appendVarint(nil, n<<3), v) }
func bytesField(n uint64, p []byte) []byte {
	out := appendVarint(nil, n<<3|2)
	out = appendVarint(out, uint64(len(p)))
	return append(out, p...)
}

type field struct {
	num, val uint64
	raw      []byte
	wt       int
}

func parseFields(p []byte) ([]field, error) {
	var out []field
	for len(p) > 0 {
		key, n := binary.Uvarint(p)
		if n <= 0 || key>>3 == 0 {
			return nil, fmt.Errorf("invalid protobuf key")
		}
		p = p[n:]
		f := field{num: key >> 3, wt: int(key & 7)}
		switch f.wt {
		case 0:
			v, n := binary.Uvarint(p)
			if n <= 0 {
				return nil, fmt.Errorf("invalid varint")
			}
			f.val = v
			p = p[n:]
		case 1:
			if len(p) < 8 {
				return nil, io.ErrUnexpectedEOF
			}
			p = p[8:]
		case 2:
			l, n := binary.Uvarint(p)
			if n <= 0 || l > uint64(len(p)-n) {
				return nil, io.ErrUnexpectedEOF
			}
			f.raw = p[n : n+int(l)]
			p = p[n+int(l):]
		case 5:
			if len(p) < 4 {
				return nil, io.ErrUnexpectedEOF
			}
			p = p[4:]
		default:
			return nil, fmt.Errorf("invalid wire type")
		}
		out = append(out, f)
	}
	return out, nil
}
func findVarint(fs []field, n uint64) (uint64, bool) {
	for _, f := range fs {
		if f.num == n && f.wt == 0 {
			return f.val, true
		}
	}
	return 0, false
}
func findBytes(fs []field, n uint64) ([]byte, bool) {
	for _, f := range fs {
		if f.num == n && f.wt == 2 {
			return f.raw, true
		}
	}
	return nil, false
}
func downwardMessage(kind uint64, dialog string, num uint64, body []byte) []byte {
	p := varintField(1, kind)
	if dialog != "" {
		p = append(p, bytesField(2, []byte(dialog))...)
	}
	if num > 0 && body != nil {
		p = append(p, bytesField(num, body)...)
	}
	return append(varintField(1, 1), bytesField(3, p)...)
}
