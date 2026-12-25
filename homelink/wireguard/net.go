package main

import (
	"context"
	"encoding/binary"
	"io"
	"net"
	"net/netip"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/net/icmp"
	"golang.org/x/net/ipv4"
	"golang.zx2c4.com/wireguard/tun"
	"gvisor.dev/gvisor/pkg/buffer"
	"gvisor.dev/gvisor/pkg/tcpip"
	"gvisor.dev/gvisor/pkg/tcpip/adapters/gonet"
	"gvisor.dev/gvisor/pkg/tcpip/checksum"
	"gvisor.dev/gvisor/pkg/tcpip/header"
	"gvisor.dev/gvisor/pkg/tcpip/link/channel"
	ip4 "gvisor.dev/gvisor/pkg/tcpip/network/ipv4"
	ip6 "gvisor.dev/gvisor/pkg/tcpip/network/ipv6"
	"gvisor.dev/gvisor/pkg/tcpip/stack"
	"gvisor.dev/gvisor/pkg/tcpip/transport/tcp"
	"gvisor.dev/gvisor/pkg/tcpip/transport/udp"
	"gvisor.dev/gvisor/pkg/waiter"
)

const (
	perDevice   = 512 // connections one device may have open
	batch       = 64
	dialTime    = 8 * time.Second
	udpQuiet    = 2 * time.Minute
	dnsQuiet    = 10 * time.Second
	maxPings    = 64
	pingTimeout = 5 * time.Second
)

// Never reachable for a device, whatever its rules say: this container, Home Assistant's internal
// network with the Supervisor on it, and addresses that aren't real destinations.
var never = prefixes("0.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.30.32.0/23", "192.0.0.0/24", "224.0.0.0/4", "240.0.0.0/4",
	"::/127", "::ffff:0:0/96", "64:ff9b::/32", "2002::/16", "2001::/32", "fe80::/10", "ff00::/8")

var private = prefixes("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "198.18.0.0/15", "fc00::/7")

func prefixes(list ...string) (out []netip.Prefix) {
	for _, p := range list {
		out = append(out, netip.MustParsePrefix(p))
	}
	return
}

func in(list []netip.Prefix, a netip.Addr) bool {
	for _, p := range list {
		if p.Contains(a) {
			return true
		}
	}
	return false
}

type rules struct {
	networks []netip.Prefix
	internet bool
	open     *atomic.Int64
}

// userNet is the "network card" WireGuard writes decrypted packets to, and the network stack behind it.
type userNet struct {
	ep      *channel.Endpoint
	stack   *stack.Stack
	events  chan tun.Event
	ctx     context.Context
	stop    context.CancelFunc
	mtu     int
	self    netip.Addr
	self6   netip.Addr
	dns     []string
	blocked []netip.Prefix
	open    atomic.Int64
	pings   chan struct{}
	mu      sync.RWMutex
	who     map[netip.Addr]*rules
	closing sync.Once
}

func newUserNet(r request) (*userNet, error) {
	u := &userNet{ep: channel.New(2048, uint32(r.MTU), ""), events: make(chan tun.Event, 4), mtu: r.MTU, self: r.Address, self6: r.Address6,
		dns: r.DNS, pings: make(chan struct{}, maxPings), who: map[netip.Addr]*rules{}}
	u.ctx, u.stop = context.WithCancel(context.Background())
	u.blocked = append(append([]netip.Prefix{}, never...), r.Blocked...)
	if mine, err := net.InterfaceAddrs(); err == nil {
		for _, a := range mine {
			if p, err := netip.ParsePrefix(a.String()); err == nil {
				u.blocked = append(u.blocked, netip.PrefixFrom(p.Addr(), p.Addr().BitLen()))
			}
		}
	}
	if len(u.dns) == 0 {
		u.dns = systemDNS()
	}
	u.stack = stack.New(stack.Options{
		NetworkProtocols:   []stack.NetworkProtocolFactory{ip4.NewProtocol, ip6.NewProtocol},
		TransportProtocols: []stack.TransportProtocolFactory{tcp.NewProtocol, udp.NewProtocol},
	})
	sack := tcpip.TCPSACKEnabled(true)
	u.stack.SetTransportProtocolOption(tcp.ProtocolNumber, &sack)
	receive := tcpip.TCPReceiveBufferSizeRangeOption{Min: 4 << 10, Default: 256 << 10, Max: 2 << 20}
	u.stack.SetTransportProtocolOption(tcp.ProtocolNumber, &receive)
	send := tcpip.TCPSendBufferSizeRangeOption{Min: 4 << 10, Default: 256 << 10, Max: 2 << 20}
	u.stack.SetTransportProtocolOption(tcp.ProtocolNumber, &send)
	tuned := tcpip.TCPModerateReceiveBufferOption(true)
	u.stack.SetTransportProtocolOption(tcp.ProtocolNumber, &tuned)
	// gVisor refuses a new connection from a port it has just seen closed, for this long. A busy
	// device uses its ports again well within the usual minute, and would then hang.
	wait := tcpip.TCPTimeWaitTimeoutOption(500 * time.Millisecond)
	u.stack.SetTransportProtocolOption(tcp.ProtocolNumber, &wait)
	if err := u.stack.CreateNIC(1, u.ep); err != nil {
		return nil, &net.OpError{Op: "nic", Err: os.NewSyscallError(err.String(), nil)}
	}
	u.stack.SetPromiscuousMode(1, true) // take packets for every address, and
	u.stack.SetSpoofing(1, true)        // answer them in that address's name
	for _, a := range []netip.Addr{u.self, u.self6} {
		number := ip4.ProtocolNumber
		if a.Is6() {
			number = ip6.ProtocolNumber
		}
		u.stack.AddProtocolAddress(1, tcpip.ProtocolAddress{Protocol: number, AddressWithPrefix: tcpip.AddrFromSlice(a.AsSlice()).WithPrefix()}, stack.AddressProperties{})
	}
	u.stack.SetRouteTable([]tcpip.Route{{Destination: header.IPv4EmptySubnet, NIC: 1}, {Destination: header.IPv6EmptySubnet, NIC: 1}})
	u.stack.SetTransportProtocolHandler(tcp.ProtocolNumber, tcp.NewForwarder(u.stack, 0, 1024, u.tcp).HandlePacket)
	u.stack.SetTransportProtocolHandler(udp.ProtocolNumber, udp.NewForwarder(u.stack, u.udp).HandlePacket)
	u.events <- tun.EventUp
	return u, nil
}

func systemDNS() (out []string) {
	raw, _ := os.ReadFile("/etc/resolv.conf")
	for _, line := range strings.Split(string(raw), "\n") {
		if f := strings.Fields(line); len(f) > 1 && f[0] == "nameserver" {
			if a, err := netip.ParseAddr(f[1]); err == nil {
				out = append(out, netip.AddrPortFrom(a, 53).String())
			}
		}
	}
	return
}

func (u *userNet) setPeers(peers []peerConfig) {
	u.mu.Lock()
	defer u.mu.Unlock()
	old := u.who
	u.who = map[netip.Addr]*rules{}
	for _, p := range peers {
		r := &rules{networks: p.Networks, internet: p.Internet, open: &atomic.Int64{}}
		if had := old[p.Address]; had != nil {
			r.open = had.open
		}
		u.who[p.Address], u.who[p.Address6] = r, r
	}
}

// allowed decides where a packet from a device may go. WireGuard has already made sure that the
// source address really belongs to the device that sent it.
func (u *userNet) allowed(from, to netip.Addr) *rules {
	u.mu.RLock()
	defer u.mu.RUnlock()
	r := u.who[from]
	if r == nil || in(u.blocked, to) || !(to.IsPrivate() || to.IsGlobalUnicast()) {
		return nil
	}
	if in(r.networks, to) || (r.internet && !in(private, to)) {
		return r
	}
	return nil
}

func (u *userNet) known(from netip.Addr) *rules {
	u.mu.RLock()
	defer u.mu.RUnlock()
	return u.who[from]
}

func address(a tcpip.Address) netip.Addr {
	out, _ := netip.AddrFromSlice(a.AsSlice())
	return out
}

// target gives the rules and the addresses to dial. The server's own address only answers DNS.
func (u *userNet) target(id stack.TransportEndpointID) (*rules, []string) {
	from, to := address(id.RemoteAddress), address(id.LocalAddress)
	if to == u.self || to == u.self6 {
		if id.LocalPort != 53 {
			return nil, nil
		}
		return u.known(from), u.dns
	}
	return u.allowed(from, to), []string{netip.AddrPortFrom(to, id.LocalPort).String()}
}

func (u *userNet) take(r *rules) bool {
	if r.open.Add(1) > perDevice {
		r.open.Add(-1)
		return false
	}
	u.open.Add(1)
	return true
}

func (u *userNet) give(r *rules) { r.open.Add(-1); u.open.Add(-1) }

func (u *userNet) dial(network string, where []string) (c net.Conn, err error) {
	d := net.Dialer{Timeout: dialTime, KeepAlive: time.Minute}
	err = io.ErrUnexpectedEOF
	for _, w := range where {
		if c, err = d.DialContext(u.ctx, network, w); err == nil {
			return
		}
	}
	return
}

func (u *userNet) tcp(req *tcp.ForwarderRequest) {
	r, where := u.target(req.ID())
	if r == nil || !u.take(r) {
		req.Complete(true)
		return
	}
	defer u.give(r)
	out, err := u.dial("tcp", where)
	if err != nil {
		req.Complete(true) // refused, so the app on the device doesn't have to wait
		return
	}
	defer out.Close()
	var wq waiter.Queue
	ep, terr := req.CreateEndpoint(&wq)
	req.Complete(terr != nil)
	if terr != nil {
		return
	}
	idle, every := tcpip.KeepaliveIdleOption(time.Minute), tcpip.KeepaliveIntervalOption(30*time.Second)
	ep.SetSockOpt(&idle)
	ep.SetSockOpt(&every)
	ep.SocketOptions().SetKeepAlive(true) // a phone that walked out of range doesn't leave its connections behind
	inside := gonet.NewTCPConn(&wq, ep)
	defer inside.Close()
	done := make(chan struct{}, 2)
	go func() {
		io.Copy(out, inside)
		out.(*net.TCPConn).CloseWrite()
		done <- struct{}{}
	}()
	go func() {
		_, err := io.Copy(inside, out)
		if err != nil {
			ep.Abort()
		}
		inside.CloseWrite()
		done <- struct{}{}
	}()
	for range 2 {
		select {
		case <-done:
		case <-u.ctx.Done():
			return
		}
	}
}

func (u *userNet) udp(req *udp.ForwarderRequest) bool {
	id := req.ID()
	r, where := u.target(id)
	if r == nil || len(where) == 0 || !u.take(r) {
		return false
	}
	var wq waiter.Queue
	ep, terr := req.CreateEndpoint(&wq)
	if terr != nil {
		u.give(r)
		return false
	}
	inside, quiet := gonet.NewUDPConn(&wq, ep), udpQuiet
	if id.LocalPort == 53 {
		quiet = dnsQuiet
	}
	go func() {
		defer u.give(r)
		defer inside.Close()
		out, err := u.dial("udp", where[:1])
		if err != nil {
			return
		}
		defer out.Close()
		var last atomic.Int64
		last.Store(time.Now().UnixNano())
		pump := func(to, from net.Conn) {
			buf := make([]byte, 65535)
			for {
				from.SetReadDeadline(time.Now().Add(quiet))
				n, err := from.Read(buf)
				if err != nil {
					if t, ok := err.(net.Error); ok && t.Timeout() && time.Since(time.Unix(0, last.Load())) < quiet {
						continue
					}
					break
				}
				last.Store(time.Now().UnixNano())
				if _, err := to.Write(buf[:n]); err != nil {
					break
				}
			}
			to.Close()
			from.Close()
		}
		go pump(out, inside)
		pump(inside, out)
	}()
	return true
}

// ping passes an echo request on as a real one, so an answer means the other side really is there.
func (u *userNet) ping(packet []byte) {
	h := header.IPv4(packet)
	if !h.IsValid(len(packet)) || h.More() || h.FragmentOffset() != 0 || int(h.HeaderLength())+8 > int(h.TotalLength()) {
		return
	}
	body := packet[h.HeaderLength():h.TotalLength()]
	from, to := address(h.SourceAddress()), address(h.DestinationAddress())
	if body[0] != byte(header.ICMPv4Echo) || (to != u.self && u.allowed(from, to) == nil) || u.known(from) == nil {
		return
	}
	data := append([]byte{}, body...)
	back := func() { u.pong(to, from, data) }
	if to == u.self {
		back()
		return
	}
	select {
	case u.pings <- struct{}{}:
	default:
		return
	}
	go func() {
		defer func() { <-u.pings }()
		c, err := icmp.ListenPacket("udp4", "0.0.0.0")
		if err != nil {
			return
		}
		defer c.Close()
		out, err := (&icmp.Message{Type: ipv4.ICMPTypeEcho, Body: &icmp.Echo{Seq: int(binary.BigEndian.Uint16(data[6:])), Data: data[8:]}}).Marshal(nil)
		if err != nil {
			return
		}
		c.SetDeadline(time.Now().Add(pingTimeout))
		if _, err := c.WriteTo(out, &net.UDPAddr{IP: to.AsSlice()}); err != nil {
			return
		}
		buf := make([]byte, 65535)
		for {
			n, who, err := c.ReadFrom(buf)
			if err != nil {
				return
			}
			if a, ok := who.(*net.UDPAddr); ok && a.AddrPort().Addr().Unmap() == to && n > 0 && buf[0] == byte(header.ICMPv4EchoReply) {
				back()
				return
			}
		}
	}()
}

func (u *userNet) pong(from, to netip.Addr, echo []byte) {
	size := header.IPv4MinimumSize + len(echo)
	raw := make([]byte, size)
	h := header.IPv4(raw)
	h.Encode(&header.IPv4Fields{TotalLength: uint16(size), TTL: 64, Protocol: uint8(header.ICMPv4ProtocolNumber),
		SrcAddr: tcpip.AddrFromSlice(from.AsSlice()), DstAddr: tcpip.AddrFromSlice(to.AsSlice())})
	h.SetChecksum(^h.CalculateChecksum())
	body := raw[header.IPv4MinimumSize:]
	copy(body, echo)
	body[0], body[2], body[3] = byte(header.ICMPv4EchoReply), 0, 0
	binary.BigEndian.PutUint16(body[2:], ^checksum.Checksum(body, 0))
	pkt := stack.NewPacketBuffer(stack.PacketBufferOptions{Payload: buffer.MakeWithData(raw)})
	defer pkt.DecRef()
	var list stack.PacketBufferList
	list.PushBack(pkt)
	u.ep.WritePackets(list)
}

// The rest is what WireGuard expects of a network card.

func (u *userNet) File() *os.File           { return nil }
func (u *userNet) Name() (string, error)    { return "homelink", nil }
func (u *userNet) MTU() (int, error)        { return u.mtu, nil }
func (u *userNet) Events() <-chan tun.Event { return u.events }
func (u *userNet) BatchSize() int           { return batch }

func (u *userNet) Read(bufs [][]byte, sizes []int, offset int) (int, error) {
	pkt := u.ep.ReadContext(u.ctx)
	if pkt == nil {
		return 0, os.ErrClosed
	}
	n := 0
	for ; pkt != nil; pkt = u.ep.Read() {
		view := pkt.ToView()
		pkt.DecRef()
		sizes[n] = copy(bufs[n][offset:], view.AsSlice())
		view.Release()
		if n++; n == len(bufs) {
			break
		}
	}
	return n, nil
}

func (u *userNet) Write(bufs [][]byte, offset int) (int, error) {
	for _, buf := range bufs {
		packet := buf[offset:]
		if len(packet) < header.IPv4MinimumSize {
			continue
		}
		number := header.IPv4ProtocolNumber
		switch packet[0] >> 4 {
		case 4:
			if packet[9] == uint8(header.ICMPv4ProtocolNumber) {
				u.ping(packet)
				continue
			}
			if packet[9] != uint8(header.TCPProtocolNumber) && packet[9] != uint8(header.UDPProtocolNumber) {
				continue
			}
		case 6:
			if len(packet) < header.IPv6MinimumSize || (packet[6] != uint8(header.TCPProtocolNumber) && packet[6] != uint8(header.UDPProtocolNumber)) {
				continue
			}
			number = header.IPv6ProtocolNumber
		default:
			continue
		}
		pkt := stack.NewPacketBuffer(stack.PacketBufferOptions{Payload: buffer.MakeWithData(packet)})
		u.ep.InjectInbound(number, pkt)
		pkt.DecRef()
	}
	return len(bufs), nil
}

func (u *userNet) Close() error {
	u.closing.Do(func() {
		u.stop()
		u.stack.RemoveNIC(1)
		u.ep.Close()
		go u.stack.Destroy()
		close(u.events)
	})
	return nil
}

// nothing is a network card without a network, for the connection test.
type nothing struct {
	events chan tun.Event
	end    chan struct{}
	once   sync.Once
}

func newNothing() *nothing {
	n := &nothing{events: make(chan tun.Event, 1), end: make(chan struct{})}
	n.events <- tun.EventUp
	return n
}
func (n *nothing) File() *os.File                         { return nil }
func (n *nothing) Name() (string, error)                  { return "test", nil }
func (n *nothing) MTU() (int, error)                      { return 1280, nil }
func (n *nothing) Events() <-chan tun.Event               { return n.events }
func (n *nothing) BatchSize() int                         { return 1 }
func (n *nothing) Write(b [][]byte, _ int) (int, error)   { return len(b), nil }
func (n *nothing) Read([][]byte, []int, int) (int, error) { <-n.end; return 0, os.ErrClosed }
func (n *nothing) Close() error                           { n.once.Do(func() { close(n.end); close(n.events) }); return nil }
