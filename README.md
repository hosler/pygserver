# pygserver - Python Game Server for Reborn

A Python implementation of the Reborn game server, supporting v6.037 protocol with Python NPC scripting.

## Features

- **v6.037 Protocol Support**: Full ENCRYPT_GEN_5 encryption/compression
- **Python NPC Scripting**: Write NPC behaviors in Python
- **Asyncio-based**: Efficient async networking
- **Compatible with pyReborn**: Connect with the pyReborn pygame client
- **List Server Integration**: Optional registration with Reborn list server for:
  - Server discovery and player browsing
  - Account verification (when enabled)
  - Cross-server messaging
  - Automatic reconnection with exponential backoff

## Quick Start

```bash
# Install
pip install -e .

# Run server
python run_server.py

# Or as a module
python -m pygserver
```

Then connect with pyReborn:
```bash
cd ../pyReborn
python -m pyreborn.example_pygame <username> <password> localhost 14900
```

## Project Structure

```
pygserver/
├── __init__.py           # Package exports
├── __main__.py           # `python -m pygserver` entry point
├── server.py             # Main GameServer class (asyncio)
├── player.py             # Player connection handling
├── level.py              # Level loading and management
├── npc.py                # NPC system with Python scripting
├── npc_motion.py         # NPC move queue (GS1 `move`, PLO_MOVE/MOVE2)
├── weapon.py             # Weapon definitions
├── gs2.py                # GS2 clientside bytecode (compile on load, serve)
├── world.py              # World/GMAP management
├── config.py             # Server configuration
├── listserver.py         # List server client (registration/verification)
├── combat.py             # Combat system (bombs, arrows, damage)
├── items.py              # Item system (ground items, chests)
├── baddy.py              # Baddy/enemy system
├── horse.py              # Horse/mount system
├── rc.py                 # RC (Remote Control) admin system
├── nc.py                 # NC (NPC Control) system
├── filesystem.py         # File serving system
├── account.py            # Account management and persistence
└── protocol/
    ├── packets.py        # Packet builders (uses reborn-protocol)
    ├── codec.py          # Re-export shim → reborn_protocol.codec
    ├── constants.py      # Re-export shim → reborn_protocol.constants
    └── encryption.py     # Re-export shim → reborn_protocol.encryption
```

The server uses the shared `reborn-protocol` library for:
- Encryption/codec (ENCRYPT_GEN_5, packet framing)
- Protocol constants (PLI/PLO/SVI/SVO packet IDs, PLPROP/NPCPROP property IDs)

## Python NPC Scripting

NPCs are scripted in Python. Create a `.py` file in the `npcs/` directory:

```python
class GreeterNPC:
    """A friendly NPC that greets players."""

    def on_created(self, npc):
        """Called when the NPC is created."""
        npc.image = "pics1.png"
        npc.x = 32.0
        npc.y = 32.0
        npc.say("Welcome!")
        npc.set_timer(5.0)

    def on_player_enters(self, npc, player):
        """Called when a player enters the level."""
        npc.say(f"Hello, {player.nickname}!")

    def on_player_chats(self, npc, player, message):
        """Called when a player chats."""
        if "hello" in message.lower():
            npc.say(f"Hi {player.nickname}!")

    def on_timeout(self, npc):
        """Called when timer expires."""
        npc.move(1, 0)  # Move right
        npc.set_timer(5.0)
```

### NPC Events

- `on_created(npc)` - NPC initialized
- `on_timeout(npc)` - Timer expired
- `on_player_enters(npc, player)` - Player entered level
- `on_player_leaves(npc, player)` - Player left level
- `on_player_chats(npc, player, message)` - Player sent chat
- `on_player_touches(npc, player)` - Player touched NPC

### NPC API

```python
# Properties
npc.id          # NPC ID
npc.name        # NPC name
npc.x, npc.y    # Position (tiles)
npc.direction   # Facing (0=up, 1=left, 2=down, 3=right)
npc.image       # Sprite image
npc.gani        # Animation name
npc.message     # Chat message
npc.flags       # Custom flags dict

# Methods
npc.move(dx, dy)              # Move by offset
npc.warp(level, x, y)         # Warp to location
npc.set_image(image)          # Set sprite
npc.set_ani(animation)        # Set animation
npc.set_timer(seconds)        # Set timeout
npc.say(text)                 # Show message
npc.hide() / npc.show()       # Visibility
npc.destroy()                 # Remove NPC
npc.get_flag(name)            # Get flag
npc.set_flag(name, value)     # Set flag
```

## Configuration

Create `serveroptions.txt`:

```ini
# Server Identity
name = My Server
description = A Python-powered game server
language = English
url = http://www.example.com/

# Network
serverport = 14900
serverip = AUTO
localip = AUTO

# List Server (Optional)
listip = listserver.graal.in
listport = 14900
# Set enable_listserver = true in Python config to activate

# Access Control
staff = admin,moderator
noverifylogin = true

# Starting Location
startlevel = onlinestartlocal.nw
startx = 30
starty = 30.5

# Limits
maxplayers = 100
```

### Gameplay options

Each is read from `serveroptions.txt` with the reference server's name and
default, and written back by `ServerConfig.to_file`:

| Option | Default | Effect |
|---|---|---|
| `baddyitems` | `false` | A dying baddy drops an item (`LevelBaddy.cpp:284`) |
| `lockplayerz` | `false` | Client Z changes are rejected (`PlayerProps.cpp:495-500`) |
| `defaultweapons` | `true` | Pickups may add the built-in weapons (`Server.h:165`); off, they are a no-op |
| `putnpcenabled` | `false` | Allows the client `PLI_PUTNPC` packet |
| `servermode` | `normal` | `kingdoms` sends PLO 176, `newworld` sends PLO 177, right at the head of every client/RC/NC login (`Player.cpp:746-752`); `normal` sends neither. `newworld` also widens the COLORS prop to 8 bytes. Read once at start-up (`Server.cpp:194-195`): an RC write is saved but takes effect at the next start |
| `generation` | unset | Unset or `modern`: a level NPC whose client half is GS2 and compiles ships it as PLO_NPCBYTECODE (131) after its props, with the SCRIPT prop zeroed and CLASS listing its joined classes (`Level.cpp:1473-1480`). `classic` / `newmain`: text SCRIPT only, never 131. A GS1 or uncompilable client half always stays text |
| `default_scriptengine`, `_client`, `_server` | unset | Engine (`gs1` / `gs2`) for a script half with no `//#GS1` / `//#GS2` first line; the first line wins, then the specific option, then the generic one. Unset: pygserver sniffs the source shape |
| `playerswordganis` | `sword` | Comma list of gani names that make the server fire `washit` on NPCs inside the sword rectangle in front of the player (`PlayerProps.cpp:373`); empty turns it off. One swing fires one `washit` even when the client also reports the hit |
| `onlystaff` | `false` | Every login whose account is not in `staff` is refused with "This server is currently restricted to staff only." (`Player.cpp:701-706`; RC and NC keep their own staff-and-IP gate), and the list server is told HQ level 0 (`ServerList.cpp:276,479`); an RC edit re-sends it |
| `dontaddserverflags` | `false` | A client `PLI_FLAGSET` / `PLI_FLAGDEL` on a flag whose name contains `server.` is swallowed (`PlayerClientPackets.cpp:663-668,705-710`); only matters with `serverside = false`, as clients never reach server flags otherwise |
| `serverside` | `true` | The NPC server is present (`Server.cpp:973-986`). With it, level links and signs are withheld from the client unless the next two options are on, and the server detects link touches and sign reads itself (`PlayerClient.cpp:1495-1500,1775-1906`) |
| `clientsidelinks`, `clientsidesigns` | `true` for a bare config, `false` when a config file omits the key | Send links / signs to the client even with `serverside` on (`Server.h:154-155`; shipped default config sets both true). Every world config we ship states both |
| `savelevels` | `false` | GS1 `updateboard2` keeps its change instead of reverting it after `respawntime` (`Level.cpp:1852-1875`); `updateboard` always reverts |
| `levelsautosave` | `false` | With `savelevels`, `updateboard2` also writes the tiles into the level file |
| `protectedweapons` | empty | Comma list of weapons added at login when missing and refused for client `PLI_NPCWEAPONDEL` (`PlayerClient.cpp:605-610`, `PlayerClientPackets.cpp:883`); names compare case-insensitively with edge whitespace ignored, and an entry naming no known weapon grants nothing |
| `disableitemdropping` | `false` | A client `PLI_ITEMADD` is answered with `PLO_ITEMDEL` and spawns nothing (`PlayerClientPackets.cpp:352-354`) |
| `noexplosions` | `false` | A client `PLI_EXPLOSION` is dropped (`PlayerClientPackets.cpp:845`) |
| `sendplayertriggers` | `true` | Off keeps client triggeractions from being relayed to the level; NPC events still run (`PlayerClientPackets.cpp:1310`) |
| `baddyrespawntime` | `60` | Seconds a dead baddy waits before respawning (`LevelBaddy.cpp:270,302`) |
| `respawntime` | `15` | Seconds until a 2x2 board change (a cut bush, a broken vase) is restored and the level is told (`Server.h:134`, `Level.cpp:1668-1672`, `LevelBoardChange.cpp:39-50`); `0` never restores. Other changes stay until the level is reloaded. A player entering the level is sent the base board and then every change in order. Client board changes never reach the level file (`Level.cpp:999-1030` saves the base tiles); on a gmap they, and their respawn, also reach the eight surrounding segments. Not in the reference: a level holds at most 1024 changes / 8192 changed tiles; at the bound respawned changes that no longer differ from the base are dropped first, otherwise the new change is refused (see `board_changes.py`) |
| `dropitemsdead` | `true` | A player whose STATUS prop goes to dead drops gralats, arrows and bombs where he stands, and the death counter rises (`PlayerClient.cpp:1898-1998`, `PlayerProps.cpp:574-580`); a sparring zone does neither. Gralats, arrows and bombs are deducted first, so with no rupee type allowed the gralats are simply lost |
| `mindeathgralats`, `maxdeathgralats` | `1`, `50` | Range of gralats dropped (capped by what the player holds); max `0` drops none. A min above max is treated as equal to max, where the reference leaves it undefined |
| `deathitemtypes` | `greenrupee,bluerupee,redrupee,goldrupee,bombs,darts` | Item names (or numbers) a death may drop; without `darts` / `bombs` no arrows / bombs go (`Server.cpp:624-635`) |
| `bushitems` | `true` | Cutting bushes, grass or swamp may lay an item (`PlayerClientPackets.cpp:112,154`); clients below 2.1 lay their own |
| `bushitemtypes` | `greenrupee,bluerupee,heart,bombs` | Items one cut rolls through, in order; rate is `spawnrate<item>`, defaulting to greenrupee 25, bluerupee 2, bombs 5, heart 5, others 0, summed cumulatively over a roll of 1-100 (`Server.cpp:603-621,1438-1453`). The `spawnrate` options are read only when `bushitemtypes` is set, as in the reference |
| `spawnrate<item>` | see above | Percent chance for that item in the bush roll |
| `vasesdrop` | `true` | Breaking a vase always lays a heart (`PlayerClientPackets.cpp:159`) |
| `enableexbodycolors` | `false` | Lets body colour values run past the 20 classic colours up to 170 when `generation` is modern or unset (`PropertySerializers.h:798-804`) |

Item drops go to every client in the level segment the item lands in, including
the one that caused them. Unlike the reference, a level holds at most 100 ground
items; that cap is the only bound on how many items a stream of cut packets can
lay, because the drop roll tests the level's base tile, which board changes
never rewrite, so every cut rolls again (`PlayerClientPackets.cpp:144-148`).
Level items expire server-side without a packet (`Level.cpp:711-716`); clients
run their own timer and answer with `PLI_ITEMDEL`, which is relayed to the
level's other players and removes the item if it is still there.
A number in `serveroptions.txt` that is not plain digits reads as 0 for
`mindeathgralats`, `maxdeathgralats`, `baddyrespawntime`, `respawntime` and
`spawnrate<item>`, with one warning in the log (`Settings.h:202-221`).
`itemdropevents`, `itemdropeventsonlyforgralats` and the item-NPC substitution
that needs an NPC server are not implemented.

### RC and NC Access

An RC, RC2 or NC login is admitted only when both hold (as on the reference
server, GServer-v2 `Player.cpp:685-694`):

1. the account is listed in the `staff` option (case-insensitive), and
2. the connecting socket address matches one entry of the account's
   admin-IP range: comma-separated, `*` matches any run and `?` one
   character, no spaces. An empty range, and the `0.0.0.0` every new account
   starts with, admit nobody. IPv4-mapped IPv6 peers match as plain IPv4.

Staff membership grants no rights. Every RC action checks only the rights
stored on the account (`PLPERM` bits). A staff member with no rights can log
in but cannot do anything. The NC login does not check the NPC-control right.
If an RC user removes that right from an account, the server drops the live
NC session of that account.

To grant access by hand, stop the server and edit `accounts/<name>.json`:

```json
"admin_rights": 1048575,
"admin_ip": "127.0.0.1,192.168.1.*"
```

`1048575` (`0xFFFFF`) is every right. Once one account can log in with the
set-rights right, use RC's player-rights editor for the rest.

### Files clients can download

`PLI_WANTFILE` and `PLI_UPDATEFILE` look a file up by name alone,
case-insensitively, under the public folders and search them recursively:
`world/` (the reference's file system root, GServer-v2 `Server.cpp:491-530`),
`levels/ gani/ ganis/ images/ sounds/ bodies/ heads/ swords/ shields/ hats/
global/`, and the first folder of every `config/foldersconfig.txt` pattern.
`accounts/`, `config/`, `logs/`, `weapons/`, `npcs/`, `scripts/`, `guilds/`,
`serverflags.txt` and anything outside the server folder are never served, and
a symlink that leaves its folder is refused.

### List Server Setup

To enable list server registration:

```python
from pygserver import GameServer, ServerConfig

config = ServerConfig.from_file("serveroptions.txt")
config.enable_listserver = True  # Enable registration
config.hq_password = "your-hq-password"  # Optional HQ password
config.hq_level = 1  # HQ access level (1-3)

server = GameServer(config)
```

When enabled, the server will:
- Register with the list server on startup
- Send player join/leave notifications
- Support account verification (if `verify_login = True`)
- Automatically reconnect if disconnected

### 3D world (our extension, off by default)

The reference server has no 3D side. With `enable3d = true` pygserver also
serves a 3D world to the 3D client (`pygserver/world3d/`):

```ini
enable3d = true
world3dfile = config/world3d.json   # default; must stay inside the server folder
```

- The server reads the world once at start from `world3dfile`: terrain (a
  heightmap or a seeded generator), sun, sky, named objects and a spawn point.
  `pygserver/world3d/config3d.py` documents the format. `config/world3d.json`
  is a small example.
- The 3D link listens on UDP `serverport + 1`. The server makes a link only for
  a game client that is logged in over TCP with the same account, address and
  password.
- The UDP endpoint limits cost, never bans: a source IP can be forged. Unlinked
  datagrams share a per-IP budget (about 100/s, burst 200; over it they are
  dropped and counted, and the budget refills). A connect request with a valid
  challenge digest for its exact address skips that budget. Challenge requests
  (each draws a 21-byte reply) have per-IP and global budgets; a linked address
  has its own small one (1/s, burst 2). A link's datagrams have a per-link budget.
- Game clients get packet 190 at login. Bare texture names resolve to images in
  the public folders. `heights.info` comes from the world. The list server entry
  gets the `3 ` prefix and HQ level 4 (with `onlystaff` on: the plain name and
  HQ level 0). If the UDP port cannot be bound (or `serverport` is 65535), the server runs and registers
  as a plain 2D server.
- Each 3D client sees the nearest 64 other players within the sky's visible
  distance (default 500 m). Positions in that view refresh at most 10 times a
  second. Chat and nickname changes go out on the tick they happen.
- A link gets the world's scene objects nearest its player first, a few at a
  time (`World3D._feed`), not all at once. The pace is the link's own: one
  400-byte datagram per 50 ms, terrain events taking 60 % of it while chunks
  are still going out, and about 67 bytes per object (about 50 objects a second
  while terrain streams, about 100 with the terrain cached). The feed keeps only
  a packet's worth of creates waiting and holds while a player update waits, so
  other players' moves are not queued behind the world.

With `enable3d` off, the server sends the same bytes as before.

3D weapons (`weapons3d` in the world file, example `weapons/weaponDayNight3D.txt`)
are delivered over the 3D link only: a client holding a link gets them after
its control object. They are never added to the account's weapons, never saved
and never announced on TCP, so a plain 2D client of the same account never sees
them. The weapon bytes sent are budgeted per account over a 10-minute window
(1 MiB), so reconnecting does not send the whole set again.

One-time cleanup, only if you ran an uncommitted build that granted 3D weapons
at login: those accounts still list the weapon (for example `DayNight3D`) in
`weapons` and may hold the flag `client.daynight3d` in their account JSON. Stop
the server, delete those two entries by hand in `accounts/<name>.json`, and
start it again. The server does not rewrite accounts for you.

#### A 3D world derived from the 2D map

```ini
enable3d = true
world3dsource = gmap:chicken        # file (default) | gmap:<name> | level:<name>
world3dwindow = 0,0                 # optional: gx0,gy0[,cols,rows], up to 4 x 4 segments
world3dpathtiles = 5,6              # optional: tile ids painted as dirt path
```

With `world3dsource` a gmap or a level, the 3D terrain, water and objects come
from the server's own tiles, so a 3D client walks the place a 2D client sees
(cross-play below). One tile is one metre
and a window of up to 4 x 4 segments fills the 256 x 256 terrain; the default
window is the whole gmap (up to 4 x 4) or 4 x 4 around the start level's
segment. North is up in both views (`world3d/tilemap.py`: 3D y runs north, 2D y
runs south). Water tiles become lowered ground with water blocks, blocking
masses at the shore (the cliffs) become rock plateaus, sand lies at shores.
Where the window is smaller than the 256 x 256 terrain, the rest is sea out to
the terrain edge (the map ends there), except on a side where the gmap goes on
past the window: that frame stays bare land.
Objects (`world3d/derive_objects.py`, at most 900): level links to other levels
as flat door markers (map seams are skipped; a marker is kept only within two
tiles of a house and moved flush against its wall), signs as posts labelled with
their first line, chests, houses from compact blocking masses of at least 3 x 3
tiles (four shapes, scaled to the footprint, on flattened ground; a mass with
rock round it instead of open ground stays terrain, a rock plateau), the
classic big tree, bushes, rocks and vases from the reference client's 2 x 2 tile
patterns, walls from one- and two-tile lines (a ragged fence ring is cut into
straight runs) and a low stone curb for other small blockers. Every object is
placed on the derived ground. The tool below prints
the count of each kind and what the cap or a slope dropped.
`world3dfile` is ignored. A gmap that is not listed in `gmaps` or cannot be
read leaves the server running 2D only, with an error in the log.

The derived world is cached in `cache3d/` under the server folder, keyed by
the level files, tile tables, options and the derive version, and read back
with the same validation as a world file. Inspect it with:

```
python -m pygserver.world3d.tools derive <server dir> [--source gmap:x] [--window 0,0] [--no-cache] [--out world.json]
```

#### Grass on the derived world

```ini
world3dgrass = true                 # default; false (also 0, no, off) sends no ground cover
```

A derived world also sends grass as replicator ghosts (`world3d/derive_cover.py`):
the client grows the pieces itself in 8 m cells round its own object (radius 4
cells, 49 to 100 small tufts a cell, the client lays them on a grid: at most
8100 pieces in reach, about 2000 to 3500 in the meadows of `chicken`), and the server
only says where. The map's walkable grass (ground, grass material, clear of
doors, signs and chests; not water, sand, rock or a blocking tile) is cut into
8 m cells (the client tests a box against a cell's corner only, so a box cannot
cut through a cell), and a cell is used when at least 60 % of its 64 tiles are
such grass (`MIN_CELL_GRASS`) and holds at most 4 sand or swamp tiles
(`MAX_CELL_BARE`, so tufts stay off beaches); pieces of a used cell also land on
its other tiles. The used cells are covered with disjoint rectangles, largest first, at
most 16 (the scene's cap): each is one `DynamicGrassReplicator` whose box admits
only those cells. On the `chicken` map that covers about 57 % of the grass. The
card texture `tuft.png` is in `assets3d/`. The replicators are
ghosted after the last scene object, so they never delay the first view. A
hand-written `world3d.json` may list its own under `replicators` (see
`world3d/config3d.py`). The wire layout and the client's rules rest on
third-party lab notes; no real client has been shown these bytes.

#### Cross-play between 2D and 3D clients

```ini
world3dcrosssee = true              # needs enable3d and world3dsource = gmap:<name>
```

With a world derived from a gmap, `world3dcrosssee` lets the two kinds of client
see each other (`world3d/bridge.py`). Off by default; off, or with a `file` or
`level:` world, the bridge is never loaded and the 2D wire is unchanged.

- A 2D player on a window segment of the gmap shows in 3D as a player figure at
  its standing point, with its nickname, chat and facing, through the same relay
  as linked 3D players. It leaves the 3D view in an interior or outside the
  window and comes back on return.
- A linked 3D player on a window segment walks its account's own 2D body: each
  move becomes the player props a 2D client would send (position, direction,
  walk/idle, segment crossings), so 2D clients see an ordinary player. Its chat
  reaches 2D as that player's chat. Steps are checked against the 2D tiles:
  walls and the map edge stop it, water does not. Only the bridge moves that
  body; the server can still warp it, and the 3D player follows.
- While the bridge drives the body the player is a *presence*: it takes no
  damage, is not hunted by baddies, triggers no NPC touch, enter, chat or gani
  events and takes no links, and its own combat, item and baddy packets are
  dropped. In an interior or outside the window it is an ordinary 2D player.
  The defaults and where each is enforced are listed in `world3d/bridge.py`.

#### The example world and the build tools

`config/world3d.json` is a small village on generated hills: a flattened green
with a stone plaza, dirt paths, three houses, a tower, trees, lanterns, crates, a
signpost and low walls, a figure for every linked player (`playershape`) and a
spawn that looks down the main path. Its textures and shapes are original,
generated files in `assets3d/` (PNG textures, `.3ds` shapes, a sky set). The
folder is public only while `enable3d` is on; a 2D-only server never serves it.
Regenerate it with `python -m pygserver.world3d.tools gen-assets assets3d`: the
same seed gives the same files (`world3d/assets_gen.py`, standard library only).

A new server directory needs `enable3d = true`, `config/world3d.json` and its own
`assets3d/` folder; there is no fallback to another directory. Without the folder
every shape and texture request fails, and the server logs one start-up warning
listing the missing names and the command that creates them:
`python -m pygserver.world3d.tools gen-assets <server dir>/assets3d`.

Terrain materials: the client draws one texture per square. A generated terrain
takes its materials by height bands unless the world file gives
`terrain.assign` (a heightmap may use it too; it excludes a hand-made
`materialmap`):

```json
"assign": {"default": "grass", "seed": 4,
           "rules": [{"material": "sand", "maxheight": 0},
                     {"material": "rock", "minslope": 0.36},
                     {"material": "dirt", "noise": {"scale": 14, "min": 0.93}}],
           "paths": [{"material": "dirt", "width": 4, "points": [[0, -90], [0, 6]]}]}
```

The first matching rule wins (`minheight`/`maxheight` in metres, `minslope`/
`maxslope` as rise over run, `noise` for blobs from a seeded noise); `paths` are
painted last. `terrain.flatten` eases the ground to a level inside a radius (a
village green). An object with `"ground": true` sits `position[2]` metres above
the terrain, and the world's `"groundspawn": true` does the same for `spawn`.
The format is documented at the top of `pygserver/world3d/config3d.py`. Put the
first texture in `materials` as the ground you want near the camera: the real
client paints its near field with it.

Tools (`python -m pygserver.world3d.tools ...`):

- `gen-assets DIR` writes the generated textures and shapes.
- `heightmap-from-image IMAGE --out FILE [--low M --high M] [--merge WORLD]`: an
  8-bit greyscale or RGB PNG (not interlaced, at most 4 million pixels) to the
  `heightmap` a world file takes, resampled to 256 x 256.
- `validate WORLD.json [--root DIR] [--strict]` loads the world as the server
  does and prints its size, heights, materials, objects and every named shape or
  texture the served folders lack (shapes' own texture names included).
- `convert-world THIRDPARTY.txt --out WORLD.json` converts a line based
  third-party world file: `object`, `sun`, `sky`, `skyoptions` (colour),
  `playershape`, `spawn` and `camera` carry over; terrain folders, water,
  ground cover, portals, weapons and unknown lines are listed as dropped.

The server also sends the terrain's material names on the text channel
(`setmaterials`), which the Python 3D client needs to texture the ground.

## GS2 clientside scripting

Weapons in `weapons/weapon<name>.txt` (GRAWP001 format) and script classes in
`scripts/<name>.txt` get their `//#CLIENTSIDE` half compiled to GS2 bytecode at
boot and served to clients on `PLI_UPDATESCRIPT` / `PLI_UPDATECLASS`:

- **Compiler**: the real GServer-v2 `gs2test` binary, found via `$GS2TEST_BIN`,
  the sibling `reborn-protocol/tests/tools/gs2test`, or `PATH`. Compiled output
  is cached beside the source as `<name>.gs2bc`, which doubles as a
  precompiled-input path when no compiler is installed.
- **No compiler, no `.gs2bc`**: scripts simply have no bytecode and the server
  keeps serving classic GS1 text exactly as before.
- **Serverside** stays Python/GS1 — only the clientside half is compiled.

`cd pyReborn && python -m game_tester --gs2` exercises this end to end.

## Protocol Support

- **Version**: 6.037 (G3D0311C)
- **Encryption**: ENCRYPT_GEN_5 (XOR cipher with compression)
- **Compression**: Dynamic (uncompressed/zlib/bz2)

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run tests
pytest
```

## Architecture

Based on GServer-v2 C++ architecture:

| C++ Class | Python Module | Purpose |
|-----------|---------------|---------|
| TServer | server.py | Main server loop |
| TPlayer | player.py | Player connections |
| TLevel | level.py | Level management |
| TNPC | npc.py | NPC system |
| TWeapon | weapon.py | Weapons |
| TMap | world.py | World/GMAP |

## License

MIT License - See LICENSE file.
