"""Version gates for game-client packet layouts."""

from reborn_protocol.codec import Gen2Codec
from reborn_protocol.constants import PLTYPE

# gs2lib clientVersions[] (IUtil.cpp:51-135, at the pinned 9bc1a0fc) in
# CLVER_* order (IUtil.h:150-218, then the NSVER_* rows). The row index is
# the version id getVersionID (IUtil.cpp:290-299) answers, and the id is what
# the reference compares: every `>= CLVER_x` gate and the allowedversions
# ranges (PlayerClient.cpp:390-414). Rows the reference leaves empty can
# never match a token.
CLIENT_VERSION_TOKEN_ROWS = (
    "",          # CLVER_UNKNOWN
    "",          # CLVER_NPCSERVER
    "G2N15041",  # CLVER_NW_2_02
    "", "GSERV007", "GSERV009", "GSERV011", "GSERV013", "GSERV014",
    "GSERV016", "GSERV018",                      # 1.20 .. 1.32
    "", "", "",                                  # 1.322, 1.323, 1.324
    "GNW20020", "", "GNW22030", "",              # 1.33, 1.331, 1.34, 1.341
    "GNW13040", "GNW10050", "GNW21050", "",      # 1.35, 1.36, 1.37, 1.371
    "GNW22060", "GNW02070", "GNW07080", "GNW12080",  # 1.38 .. 1.391
    "", "", "",                                  # 1.392, 1.4, 1.41
    "GNW13110",                                  # CLVER_1_411
    "GNW24011", "GNW23021", "GNW15041", "GNW20041", "GNW06051", "GNW24061",
    "GNW03081", "GNW31101", "GNW01012", "GNW23012", "GNW30042", "GNW19052",
    "GNW20052", "GNW12102", "GNW22122", "GNW21033", "GNW15053", "GNW28063",
    "GNW01113", "GNW03014", "GNW14015", "GNW28015",  # 2.0 .. 2.31
    "G3D16053", "G3D27063", "G3D03014",              # 3.0, 3.01, 3.041
    "G3D28095", "G3D09125", "G3D17026", "G3D26076", "G3D20126",  # 4.x
    "G3D22067", "G3D14097", "G3D26090",              # 5.07, 5.12, 5.31x
    "G3D3007A", "G3D2505C", "G3D0311C", "G3D0511C",  # 6.015 .. 6.037 Linux
    "G3D04048", "G3D18010", "G3D29090", "G3D2504D", "G3D2204D",  # iPhone, Worlds
    "", "GRNS0000", "LNX00001",                      # NSVER_* rows
)

CLVER_UNKNOWN = 0
_VERSION_ID_BY_TOKEN = {}
for _index, _token in enumerate(CLIENT_VERSION_TOKEN_ROWS):
    if _token and _token not in _VERSION_ID_BY_TOKEN:
        _VERSION_ID_BY_TOKEN[_token] = _index


def version_id(token) -> int:
    """getVersionID (gs2lib IUtil.cpp:290-299): the CLVER_* index of a login
    token, CLVER_UNKNOWN (0) for anything the table does not list."""
    if not isinstance(token, str):
        return CLVER_UNKNOWN
    return _VERSION_ID_BY_TOKEN.get(token, CLVER_UNKNOWN)


CLVER_1_411 = version_id("GNW13110")
CLVER_2_1 = version_id("GNW31101")
CLVER_4_0211 = version_id("G3D28095")
CLVER_5_12 = version_id("G3D14097")

# Login version token -> client version, the nonempty rows above paired with
# the matching clientVersionString[] number (IUtil.cpp:164-251). The
# reference compares ids; the numbers here keep the same order, so the `>=`
# gates behave alike. The NW 2.02 token sits at id 2, below every 1.x row, so
# it maps below 1.21. The iPhone / Worlds tokens map to 6.037, the last
# number, since their ids follow CLVER_6_037; so do the two NPC-server tokens
# a game client could still send (rows of the same table).
# reborn-protocol carries no such table (pyReborn has its own client-side
# VERSIONS), so it lives here until the codec library grows one.
CLIENT_VERSION_TOKENS = {
    'G2N15041': 1.0,
    'GSERV007': 1.21, 'GSERV009': 1.25, 'GSERV011': 1.27, 'GSERV013': 1.28,
    'GSERV014': 1.30, 'GSERV016': 1.31, 'GSERV018': 1.32,
    'GNW20020': 1.33, 'GNW22030': 1.34, 'GNW13040': 1.35, 'GNW10050': 1.36,
    'GNW21050': 1.37, 'GNW22060': 1.38, 'GNW02070': 1.381, 'GNW07080': 1.39,
    'GNW12080': 1.391, 'GNW13110': 1.411,
    'GNW24011': 2.0, 'GNW23021': 2.01, 'GNW15041': 2.02, 'GNW20041': 2.022,
    'GNW06051': 2.03, 'GNW24061': 2.04, 'GNW03081': 2.05, 'GNW31101': 2.1,
    'GNW01012': 2.12, 'GNW23012': 2.13, 'GNW30042': 2.14, 'GNW19052': 2.15,
    'GNW20052': 2.151, 'GNW12102': 2.16, 'GNW22122': 2.17, 'GNW21033': 2.18,
    'GNW15053': 2.19, 'GNW28063': 2.2, 'GNW01113': 2.21, 'GNW03014': 2.22,
    'GNW14015': 2.3, 'GNW28015': 2.31,
    'G3D16053': 3.0, 'G3D27063': 3.01, 'G3D03014': 3.041,
    'G3D28095': 4.0211, 'G3D09125': 4.034, 'G3D17026': 4.042,
    'G3D26076': 4.110, 'G3D20126': 4.208,
    'G3D22067': 5.07, 'G3D14097': 5.12, 'G3D26090': 5.31,
    'G3D3007A': 6.015, 'G3D2505C': 6.034, 'G3D0311C': 6.037,
    'G3D0511C': 6.037,
    'G3D04048': 6.037, 'G3D18010': 6.037, 'G3D29090': 6.037,
    'G3D2504D': 6.037, 'G3D2204D': 6.037,
    'GRNS0000': 6.037, 'LNX00001': 6.037,
}

# The version number recorded for a game client whose token the table does
# not list. The reference keeps CLVER_UNKNOWN (0), below every version gate,
# so such a client gets the oldest form of every gated packet.
UNKNOWN_CLIENT_VERSION = 0.0


def version_for_token(token):
    """The client version for a login version token, None when the token is
    not in the table (getVersionID answers CLVER_UNKNOWN)."""
    return CLIENT_VERSION_TOKENS.get(token)


def client_version(player):
    """The game client's version number, recorded at login from its token
    (UNKNOWN_CLIENT_VERSION for a token the table does not list). A
    connection with none recorded keeps the old fallback: 2.22 behind the
    list-server style Gen2Codec (RC and NC), else the supported v6 client."""
    version = getattr(player, 'client_version', None)
    if isinstance(version, (int, float)) and not isinstance(version, bool):
        return version
    session = getattr(player, 'session', None)
    return 2.22 if isinstance(getattr(session, 'codec', None), Gen2Codec) else 6.037


def is_original_client(player) -> bool:
    """Whether the reference serves this connection with PlayerClientOriginal:
    a type-0 (PLTYPE_CLIENT) login whose token resolves to CLVER_1_411 or
    below (PlayerLogin.cpp:28-43, :85-90). CLVER_UNKNOWN (0) counts, as it
    does there: `versionId <= CLVER_1_411` has no UNKNOWN exclusion. A
    connection with no version id recorded (not a game-client login) is not."""
    version = getattr(player, 'client_version_id', None)
    return (getattr(player, 'connection_type', None) == PLTYPE.CLIENT
            and isinstance(version, int) and not isinstance(version, bool)
            and version <= CLVER_1_411)
