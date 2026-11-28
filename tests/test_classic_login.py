"""Classic game-client logins (type bytes 0 and 4) and the GEN_5 partial
iteration flag.

Reference: GServer-v2 local-beta4-2026-11-27 (upstream beta4 4182ea83) and the
gs2lib it builds against (9bc1a0fc):
- PlayerLogin.cpp:79-102 (`1 << type` onto the player classes),
- PlayerClient.cpp:298-350 (cipher by type byte, the type-0 token probe, the
  key byte, the GEN_5 partial-iteration switch for 4.0211 - 5.12),
- PlayerClient.cpp:389-422 (allowedversions), :502-520 (bigmap/minimap >= 2.1),
- IPacketHandler.h:240-260, :337-339 (GEN_2/3/4 bundles, GEN_3 per packet),
- gs2lib CEncryption.cpp:24, :36-66 (GEN_3 iterator and byte removal),
  CFileQueue.cpp:220-264 (GEN_2/3 out is plain zlib, GEN_4 out bz2 + XOR).
"""

import bz2
import random
import struct
import zlib
from unittest.mock import AsyncMock, MagicMock

import pytest
from reborn_protocol.codec import Gen3Codec, Gen4Codec, Gen5Codec, ServerCodec
from reborn_protocol.encryption import CompressionType

from pygserver.account import Account, AccountManager
from pygserver.allowed_versions import (
    AllowedVersions,
    parse_allowed_versions,
    remove_comments,
    version_allowed,
)
from pygserver.config import ServerConfig
from pygserver.handlers.versions import (
    CLVER_1_411,
    CLVER_4_0211,
    CLVER_5_12,
    CLVER_UNKNOWN,
    client_version,
    version_id,
)
from pygserver.nc import NCManager
from pygserver.rc import RCManager
from pygserver.protocol.constants import PLO, PLTYPE
from pygserver.protocol.packet_codec import PacketBuilder
from pygserver.protocol.parsers import parse_login_packet
from pygserver.protocol.session_codecs import (
    MAX_INBOUND_BUNDLE,
    ServerGen2Codec,
    ServerGen3Codec,
    ServerGen4Codec,
    bunzip_bundle,
    inflate_bundle,
)
from pygserver.server import GameServer

from .test_ap_system import make_player

KEY = 7
# The GEN_3 / GEN_5 LCG from ITERATOR_START 0x04A80B38 with key 7
# (CEncryption.cpp:24, :57-59): the state after the first four steps.
STATES_KEY7 = (0xD6D1181F, 0xBB7D74A2, 0x0EA6CF31, 0x4D9F4FFC)


def login_body(type_byte, token, key=None, account="tester", password="pw",
               identity=b""):
    builder = PacketBuilder().write_gchar(type_byte)
    if key is not None:
        builder.write_gchar(key)
    return (builder.write_string(token).write_gstring(account)
            .write_gstring(password).build()) + identity


def frame(payload):
    return struct.pack(">H", len(payload)) + payload


def login_frame(type_byte, token, key=None, **kwargs):
    return frame(zlib.compress(login_body(type_byte, token, key, **kwargs)))


# -- the login packet -------------------------------------------------------------

@pytest.mark.parametrize("type_byte, token, key, generation", [
    # Type 0 and a known token straight after the type byte: no key, GEN_2.
    (0, "GSERV018", None, 2),      # 1.32
    (0, "GNW22122", None, 2),      # 2.17 without a key byte
    # Type 0 with a key byte first: the 8 bytes after the type are no token,
    # so the reference rewinds to the key and selects GEN_3.
    (0, "GNW13110", KEY, 3),       # 1.41r1
    (0, "GNW21033", KEY, 3),       # 2.18
    (0, "ZZZZZZZZ", KEY, 3),       # unknown token, still the key layout
    (4, "GNW01113", KEY, 4),       # 2.21, CLIENT2
    (4, "G3D16053", KEY, 4),       # 3.0 sent as CLIENT2
    (5, "GNW03014", KEY, 5),       # 2.22, CLIENT3
])
def test_login_layout_and_generation_follow_the_type_byte(
        type_byte, token, key, generation):
    login = parse_login_packet(
        login_body(type_byte, token, key, identity=b"win,,abc"))
    assert login["client_type"] == type_byte
    assert login["encryption_generation"] == generation
    assert login["encryption_key"] == (key if key is not None else 0)
    assert login["protocol"] == token
    assert login["username"] == "tester"
    assert login["password"] == "pw"
    assert login["client_info"] == "win,,abc"


def test_type0_login_with_the_token_bytes_exactly_on_the_wire():
    # [0x20 type 0]["GSERV018"][0x26 len 6]["tester"][0x22 len 2]["pw"]
    raw = b"\x20GSERV018\x26tester\x22pw"
    login = parse_login_packet(raw)
    assert (login["encryption_generation"], login["encryption_key"],
            login["protocol"], login["username"]) == (2, 0, "GSERV018", "tester")
    # Same build with a key byte 0x27 (key 7) in front of the token.
    raw = b"\x20\x27GNW13110\x26tester\x22pw"
    login = parse_login_packet(raw)
    assert (login["encryption_generation"], login["encryption_key"],
            login["protocol"]) == (3, 7, "GNW13110")


@pytest.mark.parametrize("raw", [b"", b"\x20", b"\x20GSE", b"\x24", b"\x24\x27",
                                 b"\x20\x27GNW1311", b"\x20GSERV018\xff"])
def test_truncated_classic_logins_parse_without_raising(raw):
    login = parse_login_packet(raw)
    assert len(login["protocol"]) <= 8


def test_key_byte_is_read_unsigned():
    # PlayerClient.cpp:335: static_cast<unsigned char>(readGChar()).
    login = parse_login_packet(b"\x24\x10GNW01113\x22ab\x22pw")
    assert login["encryption_key"] == (0x10 - 32) & 0xFF


# -- version ids ------------------------------------------------------------------

def test_version_ids_follow_the_reference_table():
    # gs2lib IUtil.h:150-218 enum order.
    assert version_id("GNW13110") == CLVER_1_411 == 29
    assert version_id("G3D28095") == CLVER_4_0211 == 55
    assert version_id("G3D14097") == CLVER_5_12 == 61
    assert version_id("") == version_id("XXXXXXXX") == CLVER_UNKNOWN
    assert version_id(None) == CLVER_UNKNOWN


# -- GEN_2 / GEN_3 / GEN_4 codecs ------------------------------------------------

def test_gen3_removes_the_byte_the_iterator_points_at():
    codec = ServerGen3Codec(KEY)
    # First packet: state 0xD6D1181F, 0x181F % 10 == 5.
    assert codec.decrypt_packet(b"ABCDE!FGHI") == b"ABCDEFGHI"
    assert codec.iterator == STATES_KEY7[0]
    # Empty packet: returned as is, the iterator does not move
    # (CEncryption.cpp:44-46).
    assert codec.decrypt_packet(b"") == b""
    assert codec.iterator == STATES_KEY7[0]
    # Second packet: state 0xBB7D74A2, 0x74A2 % 8 == 2.
    assert codec.decrypt_packet(b"ab!cdefg") == b"abcdefg"
    assert codec.iterator == STATES_KEY7[1]


def test_gen3_set_key_resets_the_iterator():
    codec = ServerGen3Codec(1)
    codec.decrypt_packet(b"xyz")
    codec.set_key(KEY)
    assert codec.iterator == 0x04A80B38
    assert codec.decrypt_packet(b"ABCDE!FGHI") == b"ABCDEFGHI"


def test_gen3_decodes_what_the_client_codec_sends():
    client = Gen3Codec(KEY)
    server = ServerGen3Codec(KEY)
    packets = [bytes([40]) + b"hello", bytes([33]) + b"x", bytes([60]) + b"a" * 300]
    for packet in packets:
        wire = client.send_packet(packet + b"\n")
        bundle = server.decode_packet(wire[2:])
        assert bundle.endswith(b"\n")
        assert server.decrypt_packet(bundle[:-1]) == packet


def test_gen2_and_gen3_send_plain_zlib_and_never_encrypt():
    for codec in (ServerGen2Codec(), ServerGen3Codec(KEY)):
        for response in (False, True):
            wire = codec.encode_packet(b"\x21abc\n", is_login_response=response)
            assert struct.unpack(">H", wire[:2])[0] == len(wire) - 2
            assert zlib.decompress(wire[2:]) == b"\x21abc\n"


def test_gen4_cipher_covers_the_first_four_groups_of_the_bz2_bundle():
    codec = ServerGen4Codec(KEY)
    wire = codec.encode_packet(b"\x21hello\n", is_login_response=True)
    body = wire[2:]
    plain = bz2.compress(b"\x21hello\n")
    keystream = b"".join(struct.pack("<I", s) for s in STATES_KEY7)
    assert len(body) == len(plain) > 16
    assert body[:16] == bytes(a ^ b for a, b in zip(plain[:16], keystream))
    assert body[16:] == plain[16:]
    assert codec.out_codec.iterator == STATES_KEY7[3]


def test_gen4_round_trips_with_the_client_codec_both_ways():
    client = Gen4Codec(KEY)
    server = ServerGen4Codec(KEY)
    for n in range(3):
        packet = bytes([40 + n]) + b"payload" * (n + 1) + b"\n"
        assert server.decode_packet(client.send_packet(packet)[2:]) == packet
        assert client.recv_packet(server.encode_packet(packet)[2:]) == packet


def test_inflate_falls_back_to_raw_deflate_on_a_bad_checksum():
    # CString::zuncompress2 (CString.cpp:936-959): the 2.x client's broken
    # Adler-32 is retried as raw DEFLATE.
    good = zlib.compress(b"\x21abc\n")
    bad = good[:-4] + b"\x00\x00\x00\x00"
    assert inflate_bundle(good) == b"\x21abc\n"
    assert inflate_bundle(bad) == b"\x21abc\n"
    assert inflate_bundle(b"\x00\x01garbage") is None


def test_inbound_bundles_are_bounded_by_the_reference_buffer():
    big = b"A" * (MAX_INBOUND_BUNDLE + 1)
    assert inflate_bundle(zlib.compress(big)) is None
    assert bunzip_bundle(bz2.compress(big)) is None
    fits = b"A" * MAX_INBOUND_BUNDLE
    assert inflate_bundle(zlib.compress(fits)) == fits
    assert bunzip_bundle(bz2.compress(fits)) == fits
    assert bunzip_bundle(b"BZh9junk") is None


def test_oversize_outbound_bundles_are_tossed():
    noise = random.Random(1).randbytes(70000)  # incompressible
    assert ServerGen2Codec().encode_packet(noise) == b""
    gen4 = ServerGen4Codec(KEY)
    assert gen4.encode_packet(noise) == b""
    assert gen4.out_codec.iterator == 0x04A80B38  # no cipher step spent


# -- the live login flow -----------------------------------------------------------

def make_server(tmp_path, **options):
    server = GameServer(ServerConfig.from_server_dir(str(tmp_path)))
    for name, value in options.items():
        setattr(server.config, name, value)
    server.rc_manager = RCManager(server)
    server.nc_manager = NCManager(server)
    manager = AccountManager(server, str(tmp_path / "accounts"))
    server.account_manager = manager
    account = Account("tester")
    account.set_password("pw")
    manager._save_account(account)
    manager._save_executor.submit(lambda: None).result()
    return server, manager


def login_player(server, reads):
    player = make_player(server)
    player.logged_in = False
    player.session.read = AsyncMock(side_effect=list(reads) + [b""] * 4)
    player.session.writer.drain = AsyncMock()
    player.session.send_login_response = AsyncMock()
    player.warp = AsyncMock()
    return player


@pytest.mark.parametrize("type_byte, token, key, codec_type, conn_type, version", [
    (0, "GSERV018", None, ServerGen2Codec, PLTYPE.CLIENT, 1.32),
    (0, "GNW13110", KEY, ServerGen3Codec, PLTYPE.CLIENT, 1.411),
    (0, "GNW22122", KEY, ServerGen3Codec, PLTYPE.CLIENT, 2.17),
    (0, "ZZZZZZZZ", KEY, ServerGen3Codec, PLTYPE.CLIENT, 0.0),
    (4, "GNW01113", KEY, ServerGen4Codec, PLTYPE.CLIENT2, 2.21),
])
async def test_classic_login_selects_the_codec_and_version(
        tmp_path, type_byte, token, key, codec_type, conn_type, version):
    server, manager = make_server(tmp_path)
    player = login_player(server, [login_frame(type_byte, token, key)])
    try:
        assert await player._handle_login() is True
    finally:
        manager._save_executor.shutdown(wait=True)
    assert type(player.session.codec) is codec_type
    assert player.connection_type == conn_type
    assert client_version(player) == version
    assert player.client_version_id == version_id(token)
    assert player.logged_in
    # A game client never gets an RC or NC session.
    assert server.rc_manager.get_session(player.id) is None
    assert server.nc_manager.get_session(player.id) is None
    assert not player.connection_type & (PLTYPE.ANYRC | PLTYPE.NC)
    if key is not None:
        assert player.session.codec.key == KEY


async def test_gen3_packets_after_login_reach_the_handlers(tmp_path):
    server, manager = make_server(tmp_path)
    client = Gen3Codec(KEY)
    first = client.send_packet(bytes([40]) + b"one\n")
    second = client.send_packet(bytes([41]) + b"two\n")
    # The login frame and the first packet arrive in one read, the second
    # packet in a later one (PlayerLogin.cpp:108 hands the rest on).
    player = login_player(server, [login_frame(0, "GNW13110", KEY) + first])
    player._dispatch_packet = AsyncMock()
    try:
        assert await player._handle_login() is True
        if len(player._buffer):
            await player._process_data(b"")
        await player._process_data(second)
    finally:
        manager._save_executor.shutdown(wait=True)
    calls = [call.args for call in player._dispatch_packet.await_args_list]
    assert calls == [(8, b"one"), (9, b"two")]


async def test_gen4_login_response_is_a_gen4_bundle(tmp_path):
    server, manager = make_server(tmp_path)
    player = login_player(server, [login_frame(4, "GNW01113", KEY)])
    del player.session.send_login_response
    player.session.writer = MagicMock()
    player.session.writer.drain = AsyncMock()
    try:
        assert await player._handle_login() is True
    finally:
        manager._save_executor.shutdown(wait=True)
    written = player.session.writer.write.call_args_list[0].args[0]
    client = Gen4Codec(KEY)
    bundle = client.recv_packet(written[2:2 + struct.unpack(">H", written[:2])[0]])
    assert bundle is not None
    ids = [chunk[0] - 32 for chunk in bundle.split(b"\n") if chunk]
    assert PLO.PLAYERPROPS in ids


async def test_login_frame_split_across_reads(tmp_path):
    server, manager = make_server(tmp_path)
    data = login_frame(0, "GSERV018")
    player = login_player(server, [data[:1], data[1:5], data[5:]])
    try:
        assert await player._handle_login() is True
    finally:
        manager._save_executor.shutdown(wait=True)
    assert isinstance(player.session.codec, ServerGen2Codec)


@pytest.mark.parametrize("token, version, bigmap_sent", [
    ("GNW03081", 2.05, False),   # 2.05r2, below CLVER_2_1
    ("GNW31101", 2.1, True),     # 2.1
    ("ZZZZZZZZ", 0.0, False),    # CLVER_UNKNOWN sits below every gate
])
async def test_bigmap_and_minimap_need_client_2_1(tmp_path, token, version, bigmap_sent):
    server, manager = make_server(
        tmp_path, bigmap="bigmap.txt,bigmap.png,0,0",
        minimap="minimap.txt,map2.png,4.25,9.25")
    player = login_player(server, [login_frame(0, token, KEY)])
    try:
        assert await player._handle_login() is True
    finally:
        manager._save_executor.shutdown(wait=True)
    lead = player.session.send_login_response.await_args.args[0]
    ids = [packet[0] - 32 for packet in lead.split(b"\n") if packet]
    assert (PLO.BIGMAP in ids) is bigmap_sent
    assert (PLO.MINIMAP in ids) is bigmap_sent
    assert PLO.RESETCLIENT in ids


# -- GEN_5 partial iteration -----------------------------------------------------

@pytest.mark.parametrize("token, partial", [
    ("G3D03014", True),    # 3.041
    ("G3D28095", False),   # 4.0211
    ("G3D09125", False),   # 4.034
    ("G3D17026", False),   # 4.042
    ("G3D26076", False),   # 4.110
    ("G3D20126", False),   # 4.208
    ("G3D22067", False),   # 5.07
    ("G3D14097", False),   # 5.12
    ("G3D26090", True),    # 5.31x
    ("G3D0311C", True),    # 6.037
    ("GNW03014", True),    # 2.22
    ("XXXXXXXX", True),    # CLVER_UNKNOWN is outside the range
])
async def test_gen5_receive_cipher_rounds_down_for_4_0211_to_5_12(
        tmp_path, token, partial):
    server, manager = make_server(tmp_path)
    player = login_player(server, [login_frame(5, token, KEY)])
    try:
        assert await player._handle_login() is True
    finally:
        manager._save_executor.shutdown(wait=True)
    codec = player.session.codec
    assert isinstance(codec, ServerCodec)
    assert codec.in_codec.allow_partial_iteration is partial
    # Receive only: the reference's output codec keeps the default.
    assert codec.out_codec.allow_partial_iteration is True


async def test_gen5_flag_is_not_set_for_a_type_4_session(tmp_path):
    # PlayerClient.cpp:349: GEN_5 only; a 3.0 build sent as CLIENT2 is GEN_4.
    server, manager = make_server(tmp_path)
    gen4 = login_player(server, [login_frame(4, "G3D16053", KEY)])
    try:
        assert await gen4._handle_login() is True
    finally:
        manager._save_executor.shutdown(wait=True)
    assert gen4.session.codec.in_codec.allow_partial_iteration is True


def short_zlib_payload():
    """A packet over 55 bytes whose zlib body is under 16 bytes and not a
    multiple of 4: the only case where the flag changes the bytes."""
    for n in range(56, 400):
        data = bytes([40]) + b"A" * n + b"\n"
        body = zlib.compress(data)
        if len(body) < 16 and len(body) % 4:
            return data
    raise AssertionError("no short zlib payload found")


async def test_gen5_5_12_frame_with_a_clear_tail_decodes(tmp_path):
    server, manager = make_server(tmp_path)
    player = login_player(server, [login_frame(5, "G3D14097", KEY)])
    player._dispatch_packet = AsyncMock()
    try:
        assert await player._handle_login() is True
        # A 5.12 client leaves the partial tail of a compressed body clear.
        client = Gen5Codec(KEY)
        client.out_codec.allow_partial_iteration = False
        data = short_zlib_payload()
        wire = client.send_packet(data)
        assert wire[2] == CompressionType.ZLIB
        await player._process_data(wire)
        # Then an uncompressed frame, which always rounds up.
        await player._process_data(client.send_packet(bytes([41]) + b"abc\n"))
    finally:
        manager._save_executor.shutdown(wait=True)
    calls = [call.args for call in player._dispatch_packet.await_args_list]
    assert calls == [(8, data[1:-1]), (9, b"abc")]


def test_a_rounding_up_receiver_misreads_the_5_12_frame():
    # Control for the test above: with the default flag the same frame does
    # not decode to the packet, so the flag is what makes it work.
    client = Gen5Codec(KEY)
    client.out_codec.allow_partial_iteration = False
    data = short_zlib_payload()
    wire = client.send_packet(data)
    server = ServerCodec(KEY)
    server._first_decode = False
    assert server.decode_packet(wire[2:]) != data


# -- allowedversions.txt ---------------------------------------------------------

FUNTIMES_STYLE = """// List of version strings.
//GNW13110 // 1.41r1
GNW22122 // 2.1.7.x
GNW01113 // 2.2.1.1
GNW03014:GNW28015
\tG3D0311C  // 6.0.3.7 (Windows)
"""


def test_old_format_lists_tokens_and_ranges():
    entries, shown = parse_allowed_versions(FUNTIMES_STYLE, "modern")
    assert entries == ["GNW22122", "GNW01113", "GNW03014:GNW28015", "G3D0311C"]
    assert shown == "GNW22122, GNW01113, GNW03014 - GNW28015, G3D0311C"
    assert version_allowed(entries, version_id("GNW22122"))
    assert version_allowed(entries, version_id("GNW14015"))   # inside range
    assert not version_allowed(entries, version_id("GNW13110"))
    assert not version_allowed(entries, CLVER_UNKNOWN)


def test_generation_range_format_picks_the_server_generation():
    text = ("[generation-range]\n"
            "classic = GNW13110 // 1.41r1\n"
            "newmain = GNW03014:GNW28015,,GNW22122\n"
            "modern = G3D14097:G3D0511C\n")
    entries, shown = parse_allowed_versions(text, "classic")
    assert entries == ["GNW13110"] and shown == "GNW13110"
    entries, shown = parse_allowed_versions(text, "newmain")
    # string::split drops the empty token, so "" never admits CLVER_UNKNOWN.
    assert entries == ["GNW03014:GNW28015", "GNW22122"]
    assert not version_allowed(entries, CLVER_UNKNOWN)
    entries, _ = parse_allowed_versions(text, "modern")
    assert version_allowed(entries, version_id("G3D0311C"))
    assert not version_allowed(entries, version_id("GNW03014"))


def test_remove_comments_follows_the_reference():
    assert remove_comments("a // b\nc") == "a \nc"
    assert remove_comments("http://x // y") == "http://x "
    assert remove_comments("a /* b */ c") == "a  c"
    assert remove_comments("a /* b") == "a * b"


def test_missing_file_admits_every_build(tmp_path):
    allowed = AllowedVersions(tmp_path / "config" / "allowedversions.txt", "modern")
    assert allowed.allows(CLVER_UNKNOWN)
    assert allowed.allows(version_id("GSERV007"))
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "allowedversions.txt").write_text("G3D0311C\n")
    assert not allowed.allows(version_id("GSERV007"))
    assert allowed.allows(version_id("G3D0311C"))


async def test_refused_build_gets_the_reference_message(tmp_path):
    server, manager = make_server(tmp_path)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "allowedversions.txt").write_text(FUNTIMES_STYLE)
    player = login_player(server, [login_frame(0, "GNW13110", KEY)])
    player.send_raw = AsyncMock()
    try:
        assert await player._handle_login() is False
    finally:
        manager._save_executor.shutdown(wait=True)
    sent = b"".join(call.args[0] for call in player.send_raw.await_args_list)
    assert sent[0] - 32 == PLO.DISCMESSAGE
    assert (b"Your client version is not allowed on this server.\rAllowed: "
            b"GNW22122, GNW01113, GNW03014 - GNW28015, G3D0311C") in sent
    assert not player.logged_in


# -- review fixes: unterminated final packet, login Adler-32, missing file ---------

def gen3_bundle(client, packets, final_newline):
    """One GEN_3 bundle of several packets: each gets its own filler byte
    (Gen3Codec.send_packet does one packet per bundle), and the last one
    keeps or drops its newline."""
    out = b""
    for index, body in enumerate(packets):
        client.out_iterator = (client.out_iterator * client.MULTIPLIER
                               + client.encryption_key) & 0xFFFFFFFF
        pos = (client.out_iterator & 0xFFFF) % (len(body) + 1)
        out += body[:pos] + b")" + body[pos:]
        if index < len(packets) - 1 or final_newline:
            out += b"\n"
    return frame(zlib.compress(out))


async def _feed(tmp_path, token, type_byte, wires):
    server, manager = make_server(tmp_path)
    player = login_player(server, [login_frame(type_byte, token, KEY)])
    player._dispatch_packet = AsyncMock()
    try:
        assert await player._handle_login() is True
        if len(player._buffer):
            await player._process_data(b"")
        for wire in wires:
            await player._process_data(wire)
    finally:
        manager._save_executor.shutdown(wait=True)
    return [call.args for call in player._dispatch_packet.await_args_list]


async def test_gen3_final_packet_without_newline_is_kept(tmp_path):
    # IPacketHandler.h:334 readString("\n") returns the rest of the buffer
    # (CString.cpp:272-290); the per-packet cipher still runs on it.
    client = Gen3Codec(KEY)
    wires = [gen3_bundle(client, [bytes([40]) + b"one", bytes([41]) + b"two"], False),
             gen3_bundle(client, [bytes([42]) + b"three"], False)]
    calls = await _feed(tmp_path, "GNW13110", 0, wires)
    assert calls == [(8, b"one"), (9, b"two"), (10, b"three")]


async def test_gen5_final_packet_without_newline_is_kept(tmp_path):
    client = Gen5Codec(KEY)
    wires = [client.send_packet(bytes([40]) + b"one\n" + bytes([41]) + b"two"),
             client.send_packet(bytes([42]) + b"three")]
    calls = await _feed(tmp_path, "GNW03014", 5, wires)
    assert calls == [(8, b"one"), (9, b"two"), (10, b"three")]


def bad_adler_frame(type_byte, token):
    good = zlib.compress(login_body(type_byte, token, KEY))
    return frame(good[:-4] + b"\x00\x00\x00\x00")


@pytest.mark.parametrize("type_byte, token", [(0, "GNW13110"), (4, "GNW01113")])
async def test_login_with_a_bad_zlib_trailer_is_accepted(tmp_path, type_byte, token):
    server, manager = make_server(tmp_path)
    player = login_player(server, [bad_adler_frame(type_byte, token)])
    try:
        assert await player._handle_login() is True
    finally:
        manager._save_executor.shutdown(wait=True)
    assert player.logged_in


@pytest.mark.parametrize("kind", ["oversize", "garbage"])
async def test_oversize_or_garbage_login_frame_is_refused(tmp_path, kind):
    server, manager = make_server(tmp_path)
    if kind == "oversize":
        body = login_body(0, "GNW13110", KEY, account="ghost") + b"A" * MAX_INBOUND_BUNDLE
        data = frame(zlib.compress(body))
    else:
        data = frame(b"\x00\x01garbage-not-deflate")
    player = login_player(server, [data])
    try:
        assert await player._handle_login() is False
    finally:
        manager._save_executor.shutdown(wait=True)
    assert not player.logged_in
    assert not list((tmp_path / "accounts").glob("ghost*"))


def test_missing_allowedversions_warns_once_per_load(tmp_path, caplog):
    allowed = AllowedVersions(tmp_path / "config" / "allowedversions.txt", "modern")
    with caplog.at_level("WARNING", logger="pygserver.allowed_versions"):
        for _ in range(3):
            assert allowed.allows(CLVER_UNKNOWN)
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "allowedversions.txt" in warnings[0].getMessage()
    assert "every client version is admitted" in warnings[0].getMessage()
