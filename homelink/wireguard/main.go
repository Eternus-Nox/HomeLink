// homelink-wireguard: a WireGuard server that needs no rights at all.
//
// The usual WireGuard changes the network of the whole machine, which takes network-administrator
// rights. This program keeps everything inside itself: WireGuard's own Go code decrypts the packets,
// Google's gVisor network stack turns them back into connections, and each connection is then opened
// as an ordinary one, if the device is allowed to go there.
//
// HomeLink starts it and talks to it in lines of JSON over stdin and stdout. Keys are never put on
// the command line, in the environment or in a file. When HomeLink goes away, so does this program.
package main

import (
	"bufio"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/netip"
	"os"
	"runtime/debug"
	"strconv"
	"strings"
	"sync"
	"time"

	"golang.org/x/crypto/curve25519"
	"golang.zx2c4.com/wireguard/conn"
	"golang.zx2c4.com/wireguard/device"
)

type peerConfig struct {
	Public   string         `json:"public"`
	Shared   string         `json:"shared"`
	Address  netip.Addr     `json:"address"`
	Address6 netip.Addr     `json:"address6"`
	Networks []netip.Prefix `json:"networks"`
	Internet bool           `json:"internet"`
	Endpoint string         `json:"endpoint"` // where it was last seen
}

type request struct {
	ID       int            `json:"id"`
	Op       string         `json:"op"`
	Private  string         `json:"private"`
	Port     int            `json:"port"`
	MTU      int            `json:"mtu"`
	Address  netip.Addr     `json:"address"`
	Address6 netip.Addr     `json:"address6"`
	DNS      []string       `json:"dns"`
	Blocked  []netip.Prefix `json:"blocked"`
	Peers    []peerConfig   `json:"peers"`
	Endpoint string         `json:"endpoint"`
	Seconds  int            `json:"seconds"`
}

type server struct {
	dev     *device.Device
	net     *userNet
	private string
	port    int
	peers   map[string]peerConfig
}

func key(text string) (string, error) {
	raw, err := base64.StdEncoding.DecodeString(text)
	if err != nil || len(raw) != 32 {
		return "", errors.New("a key isn't valid")
	}
	return hex.EncodeToString(raw), nil
}

func newPrivate() ([]byte, error) {
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return nil, err
	}
	raw[0] &= 248
	raw[31] = (raw[31] & 127) | 64
	return raw, nil
}

func public(private []byte) (string, error) {
	out, err := curve25519.X25519(private, curve25519.Basepoint)
	return base64.StdEncoding.EncodeToString(out), err
}

func logger() *device.Logger {
	return &device.Logger{Verbosef: device.DiscardLogf, Errorf: func(format string, args ...any) {
		fmt.Fprintf(os.Stderr, format+"\n", args...)
	}}
}

func (s *server) apply(r request) error {
	if s.dev == nil {
		private, err := key(r.Private)
		if err != nil {
			return err
		}
		if s.net, err = newUserNet(r); err != nil {
			return err
		}
		s.dev = device.NewDevice(s.net, conn.NewDefaultBind(), logger())
		if err := s.dev.IpcSet(fmt.Sprintf("private_key=%s\nlisten_port=%d\n", private, r.Port)); err != nil {
			return s.failed(err)
		}
		if err := s.dev.Up(); err != nil {
			return s.failed(err)
		}
		s.private, s.port, s.peers = r.Private, r.Port, map[string]peerConfig{}
	} else if s.private != r.Private || s.port != r.Port {
		return errors.New("the server's own key and port can't change while it runs")
	}
	// Only what changed is touched, so adding one device never disconnects another.
	wanted, text, greet := map[string]peerConfig{}, strings.Builder{}, []string{}
	for _, p := range r.Peers {
		pub, err := key(p.Public)
		if err != nil {
			return err
		}
		shared, err := key(p.Shared)
		if err != nil {
			return err
		}
		if !p.Address.Is4() || !p.Address6.Is6() {
			return errors.New("a device has no address")
		}
		wanted[p.Public] = p
		if old, ok := s.peers[p.Public]; ok && old.Shared == p.Shared && old.Address == p.Address && old.Address6 == p.Address6 {
			continue
		}
		fmt.Fprintf(&text, "public_key=%s\npreshared_key=%s\nreplace_allowed_ips=true\nallowed_ip=%s/32\nallowed_ip=%s/128\n", pub, shared, p.Address, p.Address6)
		if where, err := netip.ParseAddrPort(p.Endpoint); err == nil {
			fmt.Fprintf(&text, "endpoint=%s\n", where)
			greet = append(greet, pub)
		}
	}
	gone := strings.Builder{}
	for old := range s.peers {
		if _, ok := wanted[old]; !ok {
			pub, _ := key(old)
			fmt.Fprintf(&gone, "public_key=%s\nremove=true\n", pub)
		}
	}
	s.net.setPeers(r.Peers) // first the rules, then the keys: a new device never gets in without its rules
	if gone.Len()+text.Len() > 0 {
		if err := s.dev.IpcSet(gone.String() + text.String()); err != nil {
			return err
		}
	}
	s.peers = wanted
	// After a restart, devices would need up to 20 seconds to notice that they have to connect again.
	for _, pub := range greet {
		var id device.NoisePublicKey
		if id.FromHex(pub) == nil {
			if peer := s.dev.LookupPeer(id); peer != nil {
				go peer.SendHandshakeInitiation(false)
			}
		}
	}
	return nil
}

func (s *server) failed(err error) error {
	s.dev.Close()
	s.dev, s.net = nil, nil
	if strings.Contains(err.Error(), "address already in use") {
		return errors.New("the port is already in use")
	}
	return err
}

type peerStatus struct {
	Handshake int64  `json:"handshake"`
	Received  uint64 `json:"received"`
	Sent      uint64 `json:"sent"`
	Endpoint  string `json:"endpoint"`
}

func status(dev *device.Device) (map[string]*peerStatus, error) {
	text, err := dev.IpcGet()
	if err != nil {
		return nil, err
	}
	out := map[string]*peerStatus{}
	var now *peerStatus
	for _, line := range strings.Split(text, "\n") {
		name, value, _ := strings.Cut(line, "=")
		if name == "public_key" {
			raw, _ := hex.DecodeString(value)
			now = &peerStatus{}
			out[base64.StdEncoding.EncodeToString(raw)] = now
		}
		if now == nil {
			continue
		}
		switch name {
		case "last_handshake_time_sec":
			now.Handshake, _ = strconv.ParseInt(value, 10, 64)
		case "rx_bytes":
			now.Received, _ = strconv.ParseUint(value, 10, 64)
		case "tx_bytes":
			now.Sent, _ = strconv.ParseUint(value, 10, 64)
		case "endpoint":
			now.Endpoint = value
		}
	}
	return out, nil
}

// probe shakes hands with this very server over a given address, like a real device would.
func (s *server) probe(r request, lock *sync.Mutex) error {
	found, err := net.ResolveUDPAddr("udp", r.Endpoint)
	if err != nil || found.IP == nil {
		return errors.New("the name can't be found")
	}
	target := netip.AddrPortFrom(found.AddrPort().Addr().Unmap(), uint16(found.Port))
	raw, err := newPrivate()
	if err != nil {
		return err
	}
	mine, err := public(raw)
	if err != nil {
		return err
	}
	minePub, _ := key(mine)
	lock.Lock()
	if s.dev == nil {
		lock.Unlock()
		return errors.New("the server isn't running")
	}
	dev := s.dev
	home, _ := base64.StdEncoding.DecodeString(s.private)
	theirs, err := public(home)
	if err == nil {
		err = dev.IpcSet("public_key=" + minePub + "\n") // it may shake hands and nothing else: no address is allowed
	}
	lock.Unlock()
	if err != nil {
		return err
	}
	defer dev.IpcSet("public_key=" + minePub + "\nremove=true\n")
	theirPub, _ := key(theirs)
	test := device.NewDevice(newNothing(), conn.NewDefaultBind(), &device.Logger{Verbosef: device.DiscardLogf, Errorf: device.DiscardLogf})
	defer test.Close()
	if err := test.IpcSet(fmt.Sprintf("private_key=%s\npublic_key=%s\nendpoint=%s\npersistent_keepalive_interval=1\nallowed_ip=0.0.0.0/0\n",
		hex.EncodeToString(raw), theirPub, target.String())); err != nil {
		return err
	}
	if err := test.Up(); err != nil {
		return err
	}
	for end := time.Now().Add(time.Duration(max(1, min(r.Seconds, 20))) * time.Second); time.Now().Before(end); time.Sleep(100 * time.Millisecond) {
		if peers, err := status(test); err == nil && peers[theirs] != nil && peers[theirs].Handshake > 0 {
			return nil
		}
	}
	return errors.New("no answer")
}

func main() {
	// Speed isn't worth all of the memory: Home Assistant runs on the same machine.
	debug.SetGCPercent(50)
	debug.SetMemoryLimit(160 << 20)
	go func() {
		for range time.Tick(time.Minute) {
			debug.FreeOSMemory()
		}
	}()
	var out, lock sync.Mutex
	s := &server{}
	say := func(id int, result map[string]any, err error) {
		if result == nil {
			result = map[string]any{}
		}
		result["id"] = id
		if err != nil {
			result["error"] = err.Error()
		}
		text, _ := json.Marshal(result)
		out.Lock()
		defer out.Unlock()
		os.Stdout.Write(append(text, '\n'))
	}
	lines := bufio.NewScanner(os.Stdin)
	lines.Buffer(make([]byte, 0, 65536), 4<<20)
	for lines.Scan() {
		var r request
		if err := json.Unmarshal(lines.Bytes(), &r); err != nil {
			say(0, nil, errors.New("the request can't be read")) // never echo it: it may hold keys
			continue
		}
		switch r.Op {
		case "keys":
			raw, err := newPrivate()
			if err != nil {
				say(r.ID, nil, err)
				continue
			}
			shared := make([]byte, 32)
			_, err = rand.Read(shared)
			pub, err2 := public(raw)
			say(r.ID, map[string]any{"private": base64.StdEncoding.EncodeToString(raw), "public": pub, "shared": base64.StdEncoding.EncodeToString(shared)}, errors.Join(err, err2))
		case "apply":
			lock.Lock()
			err := s.apply(r)
			lock.Unlock()
			say(r.ID, nil, err)
		case "status":
			lock.Lock()
			if s.dev == nil {
				lock.Unlock()
				say(r.ID, map[string]any{"peers": map[string]any{}}, nil)
				continue
			}
			peers, err := status(s.dev)
			for name := range peers {
				if _, ok := s.peers[name]; !ok {
					delete(peers, name)
				}
			}
			say(r.ID, map[string]any{"peers": peers, "connections": s.net.open.Load()}, err)
			lock.Unlock()
		case "probe":
			go func() { say(r.ID, nil, s.probe(r, &lock)) }()
		default:
			say(r.ID, nil, errors.New("unknown request"))
		}
	}
}
