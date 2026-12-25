// homelink-turn: passes camera video on when a phone can't reach it directly.
//
// The TURN protocol itself is Pion's. This program decides who may use it and where it may lead to:
// only devices with a password from HomeLink, and only to the camera servers HomeLink names. It
// needs no rights. HomeLink talks to it in lines of JSON over stdin and stdout, so passwords are
// never on the command line, in the environment or in a file.
package main

import (
	"bufio"
	"crypto/hmac"
	"crypto/sha1"
	"encoding/base64"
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
	"sync/atomic"
	"time"

	"github.com/pion/logging"
	"github.com/pion/turn/v5"
)

const (
	realm       = "homelink"
	perUser     = 200 // a phone that opens a page with 40 cameras needs about 150
	perDevice   = 600 // everything together
	maxTCP      = 200
	maxTCPOne   = 24 // connections from one address that haven't signed in yet
	signInTime  = 15 * time.Second
	quietTime   = 11 * time.Minute
	lifetime    = 5 * time.Minute // of a place that nobody renews
	longest     = 25 * time.Hour  // a short-lived password can't be made to last longer than this
	strangers   = 30.0            // packets a second from an address that hasn't signed in
	burst       = 90.0
	maxTracked  = 8192
	socketSpace = 2 << 20
)

// Never reachable, whatever HomeLink allows: this container, Home Assistant's internal network with
// the Supervisor on it, and addresses that aren't real destinations.
var never = prefixes("0.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.30.32.0/23", "192.0.0.0/24", "224.0.0.0/4", "240.0.0.0/4", "::/0")

func prefixes(list ...string) (out []netip.Prefix) {
	for _, p := range list {
		out = append(out, netip.MustParsePrefix(p))
	}
	return
}

type request struct {
	ID     int               `json:"id"`
	Op     string            `json:"op"`
	Port   int               `json:"port"`
	Secret string            `json:"secret"`
	Users  map[string]string `json:"users"`
	Peers  []netip.Addr      `json:"peers"`
}

type relay struct {
	server  *turn.Server
	secret  string
	users   map[string]string
	own     netip.Addr
	mu      sync.Mutex
	peers   map[netip.Addr]bool
	open    map[string]string // where from: which user
	users_  map[string]int
	inside  map[netip.Addr]int     // addresses with a connection that is signed in
	buckets map[netip.Addr]*bucket // everybody else
	refused atomic.Int64
	bytes   atomic.Int64
	last    string
	lastAt  int64
}

type bucket struct {
	left float64
	at   time.Time
}

func from(a net.Addr) netip.Addr {
	p, err := netip.ParseAddrPort(a.String())
	if err != nil {
		return netip.Addr{}
	}
	return p.Addr().Unmap()
}

// password knows two kinds of users: short-lived ones that carry their own end time, and fixed ones.
func (r *relay) password(name string) (user, password string, ok bool) {
	if fixed, found := r.users[name]; found && fixed != "" {
		return name, fixed, true
	}
	until, who, found := strings.Cut(name, ":")
	end, err := strconv.ParseInt(until, 10, 64)
	now := time.Now().Unix()
	if !found || err != nil || r.secret == "" || end < now || end > now+int64(longest/time.Second) {
		return "", "", false
	}
	sum := hmac.New(sha1.New, []byte(r.secret))
	sum.Write([]byte(name))
	return who, base64.StdEncoding.EncodeToString(sum.Sum(nil)), true
}

func (r *relay) auth(a *turn.RequestAttributes) (string, []byte, bool) {
	user, password, ok := r.password(a.Username)
	if !ok {
		return "", nil, false
	}
	return user, turn.GenerateAuthKey(a.Username, a.Realm, password), true
}

func (r *relay) may(_ net.Addr, peer net.IP) bool {
	to, ok := netip.AddrFromSlice(peer)
	if !ok {
		return false
	}
	to = to.Unmap()
	for _, p := range never {
		if p.Contains(to) {
			return false
		}
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	return to != r.own && r.peers[to]
}

func (r *relay) quota(user, _ string, _ net.Addr) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	name := user
	if _, who, found := strings.Cut(user, ":"); found {
		name = who
	}
	return r.users_[name] < perUser && len(r.open) < perDevice
}

func (r *relay) created(src, _ net.Addr, proto, user, _ string, _ net.Addr, _ int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.open[proto+src.String()] = user
	r.users_[user]++
	r.inside[from(src)]++
	r.last, r.lastAt = from(src).String(), time.Now().Unix()
}

func (r *relay) deleted(src, _ net.Addr, proto, _, _ string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	user, ok := r.open[proto+src.String()]
	if !ok {
		return
	}
	delete(r.open, proto+src.String())
	if r.users_[user]--; r.users_[user] <= 0 {
		delete(r.users_, user)
	}
	if a := from(src); r.inside[a] <= 1 {
		delete(r.inside, a)
	} else {
		r.inside[a]--
	}
}

// welcome slows down addresses that keep knocking without a password, so nobody can use this
// server to flood somebody else, or guess passwords quickly.
func (r *relay) welcome(a netip.Addr) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.inside[a] > 0 {
		return true
	}
	now := time.Now()
	b := r.buckets[a]
	if b == nil {
		if len(r.buckets) >= maxTracked {
			for k, old := range r.buckets {
				if now.Sub(old.at) > 5*time.Second {
					delete(r.buckets, k)
				}
			}
			if len(r.buckets) >= maxTracked {
				return false
			}
		}
		b = &bucket{burst, now}
		r.buckets[a] = b
	}
	b.left = min(burst, b.left+now.Sub(b.at).Seconds()*strangers)
	b.at = now
	if b.left < 1 {
		return false
	}
	b.left--
	return true
}

type guardedUDP struct {
	net.PacketConn
	r *relay
}

func (g guardedUDP) ReadFrom(p []byte) (int, net.Addr, error) {
	for {
		n, a, err := g.PacketConn.ReadFrom(p)
		if err != nil || g.r.welcome(from(a)) {
			return n, a, err
		}
		g.r.refused.Add(1)
	}
}

// guardedTCP closes connections that don't sign in, and limits how many there can be.
type guardedTCP struct {
	net.Listener
	r    *relay
	mu   sync.Mutex
	all  int
	each map[netip.Addr]int
}

type guardedConn struct {
	net.Conn
	l     *guardedTCP
	who   netip.Addr
	start time.Time
	once  sync.Once
}

func (l *guardedTCP) Accept() (net.Conn, error) {
	for {
		c, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		who := from(c.RemoteAddr())
		l.mu.Lock()
		full := l.all >= maxTCP || l.each[who] >= maxTCPOne && !l.r.welcome(who)
		if !full {
			l.all++
			l.each[who]++
		}
		l.mu.Unlock()
		if full {
			l.r.refused.Add(1)
			c.Close()
			continue
		}
		return &guardedConn{Conn: c, l: l, who: who, start: time.Now()}, nil
	}
}

func (c *guardedConn) Read(p []byte) (int, error) {
	c.l.r.mu.Lock()
	_, in := c.l.r.open["TCP"+c.RemoteAddr().String()]
	c.l.r.mu.Unlock()
	end := c.start.Add(signInTime)
	if in {
		end = time.Now().Add(quietTime)
	}
	c.SetReadDeadline(end)
	n, err := c.Conn.Read(p)
	if t, ok := err.(net.Error); ok && t.Timeout() && !in {
		c.l.r.mu.Lock()
		_, in = c.l.r.open["TCP"+c.RemoteAddr().String()] // it signed in while we were waiting
		c.l.r.mu.Unlock()
		if in {
			return c.Read(p)
		}
	}
	return n, err
}

func (c *guardedConn) Close() error {
	c.once.Do(func() {
		c.l.mu.Lock()
		defer c.l.mu.Unlock()
		c.l.all--
		if c.l.each[c.who]--; c.l.each[c.who] <= 0 {
			delete(c.l.each, c.who)
		}
	})
	return c.Conn.Close()
}

// exits makes the sockets that lead to the cameras. Only UDP: video needs nothing else.
type exits struct{ r *relay }

type counted struct {
	net.PacketConn
	n *atomic.Int64
}

func (c counted) ReadFrom(p []byte) (int, net.Addr, error) {
	n, a, err := c.PacketConn.ReadFrom(p)
	c.n.Add(int64(n))
	return n, a, err
}

func (e exits) Validate() error { return nil }
func (e exits) AllocatePacketConn(turn.AllocateListenerConfig) (net.PacketConn, net.Addr, error) {
	c, err := net.ListenPacket("udp4", "0.0.0.0:0")
	if err != nil {
		return nil, nil, err
	}
	c.(*net.UDPConn).SetReadBuffer(socketSpace)
	return counted{c, &e.r.bytes}, &net.UDPAddr{IP: e.r.own.AsSlice(), Port: c.LocalAddr().(*net.UDPAddr).Port}, nil
}
func (e exits) AllocateListener(turn.AllocateListenerConfig) (net.Listener, net.Addr, error) {
	return nil, nil, errors.New("only UDP is passed on")
}
func (e exits) AllocateConn(turn.AllocateConnConfig) (net.Conn, error) {
	return nil, errors.New("only UDP is passed on")
}

func ownAddress() netip.Addr {
	list, _ := net.InterfaceAddrs()
	for _, a := range list {
		if p, err := netip.ParsePrefix(a.String()); err == nil && p.Addr().Is4() && !p.Addr().IsLoopback() {
			return p.Addr()
		}
	}
	return netip.MustParseAddr("127.0.0.1")
}

func (r *relay) start(q request) error {
	if q.Secret == "" || q.Port == 0 {
		return errors.New("a password or port is missing")
	}
	r.secret, r.users, r.own = q.Secret, q.Users, ownAddress()
	r.open, r.users_, r.inside, r.buckets = map[string]string{}, map[string]int{}, map[netip.Addr]int{}, map[netip.Addr]*bucket{}
	u, err := net.ListenPacket("udp4", fmt.Sprintf("0.0.0.0:%d", q.Port))
	if err != nil {
		return errors.New("the UDP port is already in use")
	}
	u.(*net.UDPConn).SetReadBuffer(socketSpace)
	u.(*net.UDPConn).SetWriteBuffer(socketSpace)
	t, err := net.Listen("tcp4", fmt.Sprintf("0.0.0.0:%d", q.Port))
	if err != nil {
		u.Close()
		return errors.New("the TCP port is already in use")
	}
	log := logging.NewDefaultLoggerFactory()
	log.DefaultLogLevel = logging.LogLevelDisabled // it would write down every stranger that knocks
	r.server, err = turn.NewServer(turn.ServerConfig{
		Realm: realm, AllocationLifetime: lifetime, AuthHandler: r.auth, QuotaHandler: r.quota, LoggerFactory: log,
		EventHandler:      turn.EventHandler{OnAllocationCreated: r.created, OnAllocationDeleted: r.deleted},
		PacketConnConfigs: []turn.PacketConnConfig{{PacketConn: guardedUDP{u, r}, RelayAddressGenerator: exits{r}, PermissionHandler: r.may}},
		ListenerConfigs:   []turn.ListenerConfig{{Listener: &guardedTCP{Listener: t, r: r, each: map[netip.Addr]int{}}, RelayAddressGenerator: exits{r}, PermissionHandler: r.may}},
	})
	if err != nil {
		u.Close()
		t.Close()
	}
	return err
}

func (r *relay) apply(q request) error {
	if r.server == nil {
		if err := r.start(q); err != nil {
			return err
		}
	} else if q.Secret != r.secret {
		return errors.New("the password can't change while it runs")
	}
	peers := map[netip.Addr]bool{}
	for _, p := range q.Peers {
		peers[p.Unmap()] = true
	}
	r.mu.Lock()
	r.peers = peers
	r.mu.Unlock()
	return nil
}

func main() {
	debug.SetGCPercent(50)
	debug.SetMemoryLimit(128 << 20)
	r := &relay{}
	lines := bufio.NewScanner(os.Stdin)
	lines.Buffer(make([]byte, 0, 65536), 1<<20)
	for lines.Scan() {
		var q request
		out := map[string]any{}
		err := json.Unmarshal(lines.Bytes(), &q)
		if err != nil {
			err = errors.New("the request can't be read") // never echo it: it may hold passwords
		} else {
			switch q.Op {
			case "apply":
				err = r.apply(q)
			case "status":
				r.mu.Lock()
				users := map[string]int{}
				for k, v := range r.users_ {
					users[k] = v
				}
				out["open"], out["users"], out["last"], out["last_at"] = len(r.open), users, r.last, r.lastAt
				r.mu.Unlock()
				out["bytes"], out["refused"] = r.bytes.Load(), r.refused.Load()
			default:
				err = errors.New("unknown request")
			}
		}
		out["id"] = q.ID
		if err != nil {
			out["error"] = err.Error()
		}
		text, _ := json.Marshal(out)
		os.Stdout.Write(append(text, '\n'))
	}
}
