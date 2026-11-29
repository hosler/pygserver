"""The 3D link's UDP endpoint on the game port + 1.

A public UDP port: every datagram is hostile and its source address may be spoofed. In order,
a datagram is

1. dropped when empty or longer than ``MAX_DATAGRAM_BYTES``;
2. looked up by its exact source address (IP and port). A datagram from an address with an
   established link goes to that link under the link's own budget (about 100/s, burst 200) and
   a per-tick allowance for all links together that unlinked traffic cannot spend; past either
   it is dropped and counted, never answered by a ban or a link close. A challenge request from
   a linked address is charged to a small bucket of that link, nothing shared. A spoofer who
   knows a player's IP but not the port therefore cannot touch the link;
3. from an address without a link, classified by first bit, type and length (nothing allocated);
4. a connect request whose digest is valid for its exact source address (one HMAC, before any
   string is decoded) is exempt from the per-IP budget: only a host that received our challenge
   there can produce it. One with a bad digest is dropped silently;
5. every other datagram from an address without a link is charged to its source IP's budget
   (about 100/s, burst 200); past it, dropped and counted. There is no ban of any kind: a
   source IP is spoofable, so the buckets only refill;
6. a data packet (first bit 1) or an unusable type is dropped without a reply;
7. only the packets that cost real work (challenge and connect requests from an address
   without a link) are charged to the per-tick cap for unlinked traffic, so cheap rejections
   cost nothing of it; a challenge request is answered only inside the per-IP (5/s, burst 10)
   and global challenge budgets, because a 5-byte request draws a 21-byte reply;
8. a connect request is linked only when :meth:`World3D.find_player` pairs it with exactly one
   logged-in TCP player and the link caps allow it. A request for an account that is not logged
   in yet gets no reply: the client repeats it.

One task polls every link at 20 Hz (at most one datagram per link per poll, a bounded total per
tick); an exception in one link closes that link and never stops the endpoint.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import struct
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple

from reborn_protocol.link3d import oob
from reborn_protocol.link3d.limits import MAX_DATAGRAM_BYTES
from reborn_protocol.link3d.server_handshake import (challenge_response, classify_oob, digest_is_valid,
                                                     parse_connect_request, time_bucket)

from ..admin_access import peer_ip
from .budget import TokenBucket
from .world3d import LINK_DATAGRAM_BURST, LINK_DATAGRAM_RATE, World3D  # noqa: F401 (re-exported)

logger = logging.getLogger(__name__)

Address = Tuple[str, int]

TICK_S = 0.05
#: Per source IP: datagrams, and challenge requests (each draws a 21-byte reply).
IP_DATAGRAM_RATE, IP_DATAGRAM_BURST = 100, 200
IP_CHALLENGE_RATE, IP_CHALLENGE_BURST = 5, 10
#: All sources together: challenges answered.
GLOBAL_CHALLENGE_RATE, GLOBAL_CHALLENGE_BURST = 200, 400
#: A linked address's own challenge requests (each draws a 21-byte reply): charged to nothing shared.
LINK_CHALLENGE_RATE, LINK_CHALLENGE_BURST = 1, 2
#: Challenge and connect requests from addresses without a link handled per tick (beyond it:
#: dropped unread).
MAX_RX_PER_TICK = 2000
#: Datagrams handed to all links together per tick; unlinked traffic never spends this.
MAX_LINKED_RX_PER_TICK = 4000
#: Datagrams sent per tick by the link poll.
MAX_TX_PER_TICK = 4000
#: Source IPs tracked at once (oldest forgotten first).
MAX_TRACKED_IPS = 8192


@dataclass
class EndpointStats:
    received: int = 0
    oversize: int = 0
    over_tick_budget: int = 0     # unlinked request past MAX_RX_PER_TICK
    over_link_budget: int = 0     # linked datagram past its link's budget
    over_linked_tick_budget: int = 0
    over_ip_budget: int = 0
    challenges_limited_linked: int = 0   # challenge request past its link's own bucket
    unknown_data: int = 0         # data packet from an address with no link
    bad_oob: int = 0              # failed classify_oob
    challenges: int = 0
    challenges_limited: int = 0
    connects: int = 0
    connects_silent: int = 0      # bad digest, malformed, unpaired or over a cap: no reply
    rejects: int = 0
    accepts: int = 0
    sent: int = 0
    send_errors: int = 0
    tick_errors: int = 0


class _IpState:
    __slots__ = ("datagrams", "challenges")

    def __init__(self) -> None:
        self.datagrams = TokenBucket(IP_DATAGRAM_RATE, IP_DATAGRAM_BURST)
        self.challenges = TokenBucket(IP_CHALLENGE_RATE, IP_CHALLENGE_BURST)


class Endpoint3D(asyncio.DatagramProtocol):
    def __init__(self, world: World3D, *, clock: Callable[[], float] = time.monotonic,
                 secret: Optional[bytes] = None) -> None:
        self.world = world
        self.clock = clock
        self.secret = secret if secret is not None else secrets.token_bytes(32)
        self.stats = EndpointStats()
        self.transport: Optional[Any] = None
        self._ips: "OrderedDict[str, _IpState]" = OrderedDict()
        self._global_challenges = TokenBucket(GLOBAL_CHALLENGE_RATE, GLOBAL_CHALLENGE_BURST)
        self._rx_this_tick = 0          # unlinked requests handled this tick
        self._linked_rx_this_tick = 0
        self._task: Optional[asyncio.Task] = None
        world.send = self.send

    # -- asyncio protocol -------------------------------------------------------------------

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def connection_lost(self, exc: Optional[Exception]) -> None:
        self.transport = None

    def error_received(self, exc: Exception) -> None:
        # ICMP errors for a vanished peer surface here; nothing to do.
        self.stats.send_errors += 1

    def datagram_received(self, data: bytes, addr: Any) -> None:
        try:
            self.receive(data, (str(addr[0]), int(addr[1])), self.clock())
        except Exception:   # never let one datagram stop the endpoint
            self.stats.tick_errors += 1
            logger.exception("3D endpoint: datagram handling failed")

    def send(self, data: bytes, address: Address) -> None:
        if self.transport is None:
            return
        try:
            self.transport.sendto(data, address)
            self.stats.sent += 1
        except OSError:
            self.stats.send_errors += 1

    # -- receive path ---------------------------------------------------------------------------

    def _ip_state(self, ip: str) -> _IpState:
        st = self._ips.get(ip)
        if st is None:
            if len(self._ips) >= MAX_TRACKED_IPS:
                self._ips.popitem(last=False)
            st = self._ips[ip] = _IpState()
        else:
            self._ips.move_to_end(ip)
        return st

    def receive(self, data: bytes, address: Address, now: float) -> None:
        stats = self.stats
        stats.received += 1
        if not data or len(data) > MAX_DATAGRAM_BYTES:
            stats.oversize += 1
            return
        session = self.world.by_address.get(address)
        if session is not None:
            self._receive_linked(session, data, address, now)
            return
        kind = classify_oob(data)
        exempt = False
        if kind == oob.CONNECT_REQUEST:
            # Digest at the fixed bytes 5..21: valid only for a host that got our challenge at
            # this exact address, so it needs no junk budget. A bad one is junk: silent drop.
            exempt = digest_is_valid(struct.unpack_from("<4I", data, 5), self.secret, address,
                                     time_bucket(now))
        ip = peer_ip(address[0]) or address[0]
        st = self._ip_state(ip)
        if not exempt and not st.datagrams.take(now):
            stats.over_ip_budget += 1       # dropped and counted; no ban, the bucket refills
            return
        if data[0] & 1:
            stats.unknown_data += 1     # never answer a data packet from an unknown address
            return
        if kind is None:
            stats.bad_oob += 1
            return
        if kind not in (oob.CHALLENGE_REQUEST, oob.CONNECT_REQUEST):
            return                      # e.g. a disconnect for no link: nothing to do
        if kind == oob.CONNECT_REQUEST and not exempt:
            stats.connects += 1
            stats.connects_silent += 1  # the digest is not ours: no reply at all
            return
        if self._rx_this_tick >= MAX_RX_PER_TICK:
            stats.over_tick_budget += 1
            return
        self._rx_this_tick += 1
        self._handle_request(kind, data, address, ip, st, now)

    def _receive_linked(self, session: Any, data: bytes, address: Address, now: float) -> None:
        """A datagram from the exact address of an established link: the link's own budget and
        the links' per-tick allowance apply, nothing keyed by IP."""
        stats = self.stats
        if not session.rx_bucket.take(now):
            stats.over_link_budget += 1
            return
        if self._linked_rx_this_tick >= MAX_LINKED_RX_PER_TICK:
            stats.over_linked_tick_budget += 1
            return
        self._linked_rx_this_tick += 1
        if data[0] & 1:
            self.world.receive(session, data, now)
            return
        kind = classify_oob(data)
        if kind is None:
            stats.bad_oob += 1
            return
        if kind == oob.DISCONNECT:
            self.world.receive(session, data, now)
            return
        if kind in (oob.CHALLENGE_REQUEST, oob.CONNECT_REQUEST):
            # A client restarting its link from the same address. A challenge request is charged
            # to this link's own bucket only: never to the IP-wide one its NAT mates share.
            if kind == oob.CHALLENGE_REQUEST:
                if not session.challenge_bucket.take(now):
                    stats.challenges_limited_linked += 1
                    return
                reply = challenge_response(data, self.secret, address, time_bucket(now))
                if reply is not None:
                    stats.challenges += 1
                    self.send(reply, address)
                return
            self._on_connect(data, address, session.ip, now)

    def _handle_request(self, kind: int, data: bytes, address: Address, ip: str, st: _IpState,
                        now: float) -> None:
        stats = self.stats
        if kind == oob.CHALLENGE_REQUEST:
            if not st.challenges.take(now) or not self._global_challenges.take(now):
                stats.challenges_limited += 1
                return
            reply = challenge_response(data, self.secret, address, time_bucket(now))
            if reply is not None:
                stats.challenges += 1
                self.send(reply, address)
            return
        if kind == oob.CONNECT_REQUEST:
            self._on_connect(data, address, ip, now)

    def _on_connect(self, data: bytes, address: Address, ip: str, now: float) -> None:
        stats = self.stats
        stats.connects += 1
        decision = parse_connect_request(data, self.secret, address, time_bucket(now))
        if decision is None:
            stats.connects_silent += 1   # malformed, or the digest is not ours: no reply at all
            return
        if decision.reply is not None:   # the address took our challenge: it may hear the reason
            stats.rejects += 1
            self.send(decision.reply, address)
            return
        req = decision.request
        if req is None:
            stats.connects_silent += 1
            return
        old = self.world.by_address.get(address)
        if old is not None and old.link.connect_sequence == (req.sequence & 0xFFFFFFFF):
            self.send(old.link.accept, address)      # a repeated request: the same accept again
            return
        player = self.world.find_player(req, address)
        if player is None or not self.world.link_allowed(player, ip):
            stats.connects_silent += 1
            return
        session = self.world.attach(player, req, address, now)
        stats.accepts += 1
        self.send(session.link.accept, address)

    # -- the tick -------------------------------------------------------------------------------

    async def tick(self, now: float) -> None:
        self._rx_this_tick = 0
        self._linked_rx_this_tick = 0
        await self.world.service(now, MAX_TX_PER_TICK)

    async def run(self) -> None:
        """Poll the links at 20 Hz until cancelled."""
        while True:
            try:
                await self.tick(self.clock())
            except asyncio.CancelledError:
                raise
            except Exception:
                self.stats.tick_errors += 1
                logger.exception("3D endpoint tick failed")
            await asyncio.sleep(TICK_S)

    def start_ticking(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self.run())

    async def close(self) -> None:
        """Stop the tick, send every link its disconnect, close the socket."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self.world.close_all()
        if self.transport is not None:
            self.transport.close()
            self.transport = None


async def open_endpoint(world: World3D, host: str, port: int) -> Endpoint3D:
    """Bind the UDP socket and start the tick."""
    loop = asyncio.get_running_loop()
    _transport, protocol = await loop.create_datagram_endpoint(
        lambda: Endpoint3D(world), local_addr=(host, port))
    protocol.start_ticking()
    return protocol
