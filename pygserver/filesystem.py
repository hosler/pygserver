"""
pygserver.filesystem - File serving system

Handles file requests, large file transfers, and RC file browser.
Based on GServer-v2 file serving implementation.
"""

import asyncio
import logging
import os
import re
import stat
import hashlib
import time
import weakref
import zlib
from pathlib import Path
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional, List, Dict, Set, Tuple, BinaryIO

from .world3d import active_world3d
from .protocol.constants import PLO
from .text_safety import has_control_chars
from .protocol.packets import (
    PacketBuilder,
    build_file,
    build_raw_data_announcement,
    build_file_send_failed,
    build_file_uptodate,
    build_large_file_start,
    build_large_file_end,
    build_large_file_size,
    build_update_package_is_updated,
)

if TYPE_CHECKING:
    from .server import GameServer
    from .player import Player

logger = logging.getLogger(__name__)


@dataclass
class FileInfo:
    """Information about a file for directory listings."""
    name: str
    size: int
    is_directory: bool
    modified_time: float = 0.0


@dataclass
class PendingUpload:
    """Tracks a large file upload in progress."""
    filename: str
    expected_size: int
    received_data: bytearray = field(default_factory=bytearray)
    player_id: int = 0

    @property
    def complete(self) -> bool:
        return len(self.received_data) >= self.expected_size


@dataclass
class PendingDownload:
    """Tracks a large file download in progress."""
    filename: str
    total_size: int
    sent_bytes: int = 0
    player_id: int = 0


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class FileSystem:
    """
    Manages file serving for game clients.

    Handles:
    - File requests (levels, ganis, images, sounds)
    - Large file transfers (chunked)
    - File checksum verification
    - RC file browser operations
    """

    def __init__(self, server: 'GameServer', base_path: str = "."):
        self.server = server
        self.base_path = Path(base_path)

        # File type directories
        self.file_dirs: Dict[str, Path] = {
            'levels': self.base_path / 'levels',
            'gani': self.base_path / 'gani',
            'images': self.base_path / 'images',
            'sounds': self.base_path / 'sounds',
            'scripts': self.base_path / 'scripts',
            'world': self.base_path / 'world',
        }

        # Pending transfers
        self._uploads: Dict[int, PendingUpload] = {}  # player_id -> PendingUpload
        self._downloads: Dict[int, PendingDownload] = {}  # player_id -> PendingDownload

        # File cache (filename -> (checksum, data))
        self._cache: Dict[str, Tuple[int, bytes]] = {}
        self._cache_max_size = 50 * 1024 * 1024  # 50MB cache
        self._cache_current_size = 0

        # Settings
        # Both match GServer-v2 (server/src/player/Player.cpp: `fileData.size()
        # > 32000` selects the large-file path, and each chunk is clamped to
        # 32000). Ours was 64KB, so a file between 32001 and 65536 bytes went
        # out as one ordinary PLO_FILE where the reference server would have
        # chunked it - and pyReborn's `--tier1 large_file_transfer`, whose
        # fixture is 45000 bytes, never entered this path at all and passed
        # without exercising the thing it is named for.
        self.large_file_threshold = 32000
        self.chunk_size = 32000
        self.max_file_size = 10 * 1024 * 1024  # 10MB max

        # Lowercase name -> files under the public roots (see _find_file).
        self._public_index: Dict[str, List[Path]] = {}
        self._public_index_time = float('-inf')
        # Bare names (lower case) that missed in the current index, so a
        # package naming many absent files costs no lookups next time.
        # Cleared whenever the index is rebuilt or dropped; never used to
        # serve anything, only to skip a lookup that would miss.
        self._miss_cache: Set[str] = set()
        # (public roots, {directory: mtime_ns}) recorded by the last scan, and
        # whether any of those mtimes was too fresh to trust (see
        # _public_tree_changed).
        self._public_signature: Optional[tuple] = None
        self._public_signature_racy = True
        # (nofoldersconfig, sharefolder) the index was built for; a change
        # (RC_SERVEROPTIONSSET, a config reload) drops the index on the next
        # lookup, so a removed share stops being served at once.
        self._folder_options: Optional[tuple] = None

        # Bare names each game client has been sent, for PLO 187
        # (Player.cpp:547-550 records them, Server.Init.cpp:482-487 reads them).
        # Weak, so a disconnected player's set goes with it.
        self._known_files: 'weakref.WeakKeyDictionary' = weakref.WeakKeyDictionary()

        # Update packages (`.gupd`, PLI 159) resolve through this file system.
        from .update_packages import UpdatePackageManager
        self.packages = UpdatePackageManager(self)

        # Create directories
        self._ensure_directories()

    def _ensure_directories(self):
        """Ensure all file directories exist."""
        for dir_path in self.file_dirs.values():
            dir_path.mkdir(parents=True, exist_ok=True)

    # =========================================================================
    # File Request Handling
    # =========================================================================

    async def handle_want_file(self, player: 'Player', filename: str):
        """
        Handle PLI_WANTFILE - Client requesting a file.

        Args:
            player: Player requesting file
            filename: Requested filename
        """
        logger.debug(f"Player {player.id} wants file: {filename}")

        if await self.refuse_level_file(player, filename):
            return

        world3d = active_world3d(self.server)
        if world3d is not None and await self._send_3d_file(player, filename, world3d):
            return

        # Find file
        file_path = self._find_file(filename)
        if not file_path:
            logger.warning(f"File not found: {filename}")
            packet = build_file_send_failed(self.failure_file_name(filename))
            await player.send_raw(packet)
            return

        self.remember_sent_file(player, filename)
        await self.send_resolved_file(player, filename, file_path)

    # -- our 3D extension (world3d/) -------------------------------------------------

    # Image types a 3D client's bare texture stem may name, in the order tried.
    ASSET_3D_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.tga', '.dds')
    HEIGHTS_INFO = 'heights.info'
    # Public only while the 3D side runs: see public_dirs.
    ASSETS_3D_DIR = 'assets3d'

    async def _send_3d_file(self, player: 'Player', filename: str, world3d) -> bool:
        """The 3D client's requests the 2D path cannot answer: `heights.info`
        comes from the world definition, and a bare texture stem (no
        extension) resolves through find_3d_asset. False to fall through to
        the normal lookup (which also sends the failure packet)."""
        if filename == self.HEIGHTS_INFO and world3d.definition.heights_info:
            data = world3d.definition.heights_info
            packet = build_file(filename, data, world3d.definition.mod_time)
            await player.send_raw(build_raw_data_announcement(len(packet)) + packet)
            return True
        path = self.find_3d_asset(filename)
        if path is None:
            return False
        self.remember_sent_file(player, filename)
        await self.send_resolved_file(player, filename, path)
        return True

    def missing_3d_files(self, scene) -> List[str]:
        """Names the 3D world uses (object and player shapes, terrain material textures, sky
        textures, replicator shapes and cover textures) that the public folders cannot answer, in first-use
        order."""
        shapes = [o.shape for o in scene.objects] + [scene.player_shape]
        textures = list(scene.terrain.material_names) if scene.terrain is not None else []
        textures += [t for t in scene.sky.textures.split(',')]
        for water in getattr(scene, 'waters', ()):
            textures += [*water.textures, *water.submerge_textures]
        # Replicators name their files like world3d/tools.py validate does: a shape replicator's are shapes,
        # every other kind's (grass) are card textures, asked for with their extension.
        for rep in getattr(scene, 'replicators', ()):
            names = [n.strip() for n in rep.shape_files.split(',') if n.strip()]
            if rep.kind == 'DynamicShapeReplicator':
                shapes += names
            else:
                textures += [n.rsplit('.', 1)[0] if '.' in n else n for n in names]
        missing: List[str] = []
        for name in shapes:
            if not name or name in missing:
                continue
            if self._lookup_public(name) is None and not (self._maybe_rescan() and self._lookup_public(name)):
                missing.append(name)
        for stem in textures:
            if stem and stem not in missing and self.find_3d_asset(stem) is None:
                missing.append(stem)
        return missing

    def find_3d_asset(self, stem: str) -> Optional[Path]:
        """A texture named by its bare stem: `<stem><ext>` for the image
        extensions above, case-insensitively, inside the public folders only
        (the same index `_find_file` uses: no level files, nothing outside
        those folders, no link leaving its folder). None when nothing matches."""
        if (not isinstance(stem, str) or not stem or '.' in stem
                or not self.is_bare_filename(stem)):
            return None
        self._check_folder_options()
        roots = []
        for root in self.public_dirs():
            try:
                roots.append(root.resolve())
            except OSError:
                continue
        for extension in self.ASSET_3D_EXTENSIONS:
            name = stem + extension
            found = self._lookup_public(name)
            if found is None and self._maybe_rescan():
                found = self._lookup_public(name)
            if found is None or self.is_level_file_name(found.name):
                continue
            try:
                real = found.resolve()
            except OSError:
                continue
            if any(_is_under(real, root) for root in roots):
                return found
        return None

    # Extensions Player::sendFile refuses (Player.cpp:561-563, origin/beta4):
    # a level file never travels over the file path, only as board packets.
    LEVEL_FILE_EXTENSIONS = ('.nw', '.graal', '.zelda')

    @classmethod
    def is_level_file_name(cls, filename: str) -> bool:
        """std::filesystem::path::extension() of the name, compared exactly
        (case-sensitive, last dot of the final component, a leading-dot-only
        name has none) against the level extensions."""
        last = str(filename).rsplit('/', 1)[-1]
        dot = last.rfind('.')
        if dot <= 0 or last in ('.', '..'):
            return False
        return last[dot:] in cls.LEVEL_FILE_EXTENSIONS

    @staticmethod
    def failure_file_name(filename: str) -> str:
        """Name Player::sendFile puts in PLO_FILESENDFAILED: the final path
        component, `fs::getANSIFileName(file)` = `file.filename()`
        (File.cpp:51-58, Player.cpp:557). On the reference's POSIX build only
        '/' separates components; a trailing '/' leaves an empty name."""
        return str(filename).rsplit('/', 1)[-1]

    async def refuse_level_file(self, player: 'Player', filename: str) -> bool:
        """First check of Player::sendFile (Player.cpp:561-563): a level file
        answers PLO_FILESENDFAILED with the final path component, before anything is
        recorded or looked up. Every sendFile caller (PLI_WANTFILE, the
        stale-copy branch of PLI_UPDATEFILE / PLI_VERIFYWANTSEND, update
        packages, RC file download) is covered by calling this first.
        True when the request was refused."""
        if not self.is_level_file_name(filename):
            return False
        await player.send_raw(build_file_send_failed(self.failure_file_name(filename)))
        return True

    async def send_resolved_file(self, player: 'Player', filename: str,
                                 file_path: Path):
        """Send an already resolved file as PLO_FILE, or chunked between
        PLO_LARGEFILESTART/END above `large_file_threshold`
        (Player.cpp:608-651); PLO_FILESENDFAILED when it is gone or above
        `max_file_size`."""
        if await self.refuse_level_file(player, filename):
            return
        try:
            file_size = file_path.stat().st_size
        except OSError:
            await player.send_raw(build_file_send_failed(self.failure_file_name(filename)))
            return
        if file_size > self.max_file_size:
            logger.warning(f"File too large: {filename} ({file_size} bytes)")
            packet = build_file_send_failed(self.failure_file_name(filename))
            await player.send_raw(packet)
            return

        # Send file
        if file_size > self.large_file_threshold:
            await self._send_large_file(player, filename, file_path)
        else:
            await self._send_file(player, filename, file_path)

    # -- PLO 187 -------------------------------------------------------------

    # Names remembered per player; a client asking for more stops being
    # tracked past this (only files that exist are recorded at all).
    MAX_KNOWN_FILES = 4096

    def remember_sent_file(self, player: 'Player', filename: str):
        """Record the bare name a game client fetched, so a later change to
        that file can tell it (Player.cpp:547-550)."""
        if not isinstance(filename, str):
            return
        name = filename.replace('\\', '/').rsplit('/', 1)[-1]
        try:
            known = self._known_files.setdefault(player, set())
        except TypeError:
            return      # not weak-referenceable (a test double)
        if len(known) < self.MAX_KNOWN_FILES:
            known.add(name)

    def has_seen_file(self, player: 'Player', name: str) -> bool:
        try:
            return name in self._known_files.get(player, ())
        except TypeError:
            return False

    async def notify_file_modified(self, file_path: Path):
        """PLO_UPDATEPACKAGEISUPDATED to every game client that fetched the
        file before (Server.Init.cpp:468-487): modern generation only, never
        for a `.gupd` (the package itself is re-read by mtime instead), and
        only for files a client can fetch at all."""
        name = Path(file_path).name
        if name.endswith('.gupd') or not self.is_bare_filename(name):
            return
        # Server.Init.cpp:468 sends it only for the modern generation. Unset
        # counts as modern here, the same rule as GS2ScriptManager.
        # npc_bytecode_enabled (gs2.py): pygserver serves 6.037 clients only.
        generation = str(getattr(getattr(self.server, 'config', None),
                                 'generation', '') or '').strip().lower()
        if generation not in ('', 'modern'):
            return
        if not self._is_public_path(Path(file_path)):
            return
        packet = build_update_package_is_updated(name)
        for player, known in list(self._known_files.items()):
            if name in known:
                try:
                    await player.send_raw(packet)
                except Exception as error:   # one dead socket must not stop the rest
                    logger.debug("PLO 187 to %s failed: %s",
                                 getattr(player, 'id', '?'), error)

    def _is_public_path(self, file_path: Path) -> bool:
        try:
            resolved = file_path.resolve()
        except (OSError, RuntimeError):
            return False
        for root in self.public_dirs():
            try:
                resolved.relative_to(root.resolve())
                return True
            except (OSError, ValueError, RuntimeError):
                continue
        return False

    def _schedule_modified(self, file_path: Path):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self.notify_file_modified(file_path))

    async def handle_update_file(
            self, player: 'Player', mod_time: int, filename: str):
        """Send a file only when its modification time has changed."""
        file_path = self._find_file(filename)
        if file_path and mod_time == int(file_path.stat().st_mtime):
            await player.send_raw(build_file_uptodate(filename))
            return
        await self.handle_want_file(player, filename)

    async def handle_verify_want_send(self, player: 'Player', checksum: int, filename: str):
        """
        Handle PLI_VERIFYWANTSEND - Client wants file if checksum differs.

        Args:
            player: Player requesting file
            checksum: Client's checksum of the file
            filename: Requested filename
        """
        logger.debug(f"Player {player.id} verify file: {filename} (checksum={checksum})")

        # A `.gupd` skips the checksum and is always resent, so the client
        # answers with a fresh PLI 159 (PlayerClientPackets.cpp:1436-1445).
        if filename.endswith('.gupd'):
            await self.handle_want_file(player, filename)
            return

        # Find file
        file_path = self._find_file(filename)
        if not file_path:
            packet = build_file_send_failed(self.failure_file_name(filename))
            await player.send_raw(packet)
            return

        # Calculate server checksum
        server_checksum = self._calculate_checksum(file_path)

        if server_checksum == checksum:
            # File is up to date
            packet = build_file_uptodate(filename)
            await player.send_raw(packet)
        else:
            # Send updated file
            await self.handle_want_file(player, filename)

    async def _send_file(self, player: 'Player', filename: str, file_path: Path):
        """
        Send a small file to player.

        Args:
            player: Player to send to
            filename: Filename to report
            file_path: Path to file
        """
        try:
            # Blocking disk I/O off the event loop (run_in_executor rather than
            # asyncio.to_thread since this project targets Python 3.8+, which
            # predates to_thread).
            loop = asyncio.get_event_loop()
            mod_time = self._mod_time(file_path)
            data = await loop.run_in_executor(None, file_path.read_bytes)

            # PLO_FILE carries raw bytes (with newlines), so announce its full
            # length via PLO_RAWDATA first; the codec compresses the stream.
            file_packet = build_file(filename, data, mod_time)
            announcement = build_raw_data_announcement(len(file_packet))
            await player.send_raw(announcement + file_packet)

            logger.debug(f"Sent file {filename} to player {player.id} ({len(data)} bytes)")

        except Exception as e:
            logger.error(f"Error sending file {filename}: {e}")
            packet = build_file_send_failed(self.failure_file_name(filename))
            await player.send_raw(packet)

    @staticmethod
    def _mod_time(file_path: Path) -> int:
        """Whole-second mtime for PLO_FILE's GInt5 field, which every chunk
        carries (Player.cpp:573, 644); 0 if the file cannot be stat'ed."""
        try:
            return max(0, int(file_path.stat().st_mtime))
        except OSError:
            return 0

    async def _send_large_file(self, player: 'Player', filename: str, file_path: Path):
        """
        Send a large file to player in chunks.

        Args:
            player: Player to send to
            filename: Filename to report
            file_path: Path to file
        """
        try:
            file_size = file_path.stat().st_size
            mod_time = self._mod_time(file_path)

            # Send start packet
            packet = build_large_file_start(filename)
            await player.send_raw(packet)

            # Send size
            packet = build_large_file_size(file_size)
            await player.send_raw(packet)

            # Track download
            self._downloads[player.id] = PendingDownload(
                filename=filename,
                total_size=file_size,
                player_id=player.id
            )

            # Send file in chunks, with the blocking open()/read() calls each
            # pushed to a worker thread (run_in_executor, not asyncio.to_thread
            # - this project targets Python 3.8+) so a large file transfer
            # doesn't stall the event loop for every other connection. The
            # await player.send_raw() calls between chunks already yield, so
            # this keeps that chunk-at-a-time behavior.
            loop = asyncio.get_event_loop()
            f = await loop.run_in_executor(None, open, file_path, 'rb')
            try:
                while True:
                    chunk = await loop.run_in_executor(None, f.read, self.chunk_size)
                    if not chunk:
                        break

                    # Repeat the complete file header so each raw chunk dispatches as PLO_FILE.
                    file_packet = build_file(filename, chunk, mod_time)
                    announcement = build_raw_data_announcement(len(file_packet))
                    await player.send_raw(announcement + file_packet)

                    self._downloads[player.id].sent_bytes += len(chunk)
            finally:
                await loop.run_in_executor(None, f.close)

            # Send end packet
            packet = build_large_file_end(filename)
            await player.send_raw(packet)

            # Clean up
            del self._downloads[player.id]

            logger.info(f"Sent large file {filename} to player {player.id} ({file_size} bytes)")

        except Exception as e:
            logger.error(f"Error sending large file {filename}: {e}")
            if player.id in self._downloads:
                del self._downloads[player.id]
            packet = build_file_send_failed(self.failure_file_name(filename))
            await player.send_raw(packet)

    # =========================================================================
    # Upload Handling
    # =========================================================================

    async def handle_large_file_start(self, player: 'Player', size: int, filename: str):
        """
        Handle start of large file upload.

        Args:
            player: Player uploading
            size: Expected file size
            filename: Target filename
        """
        self._uploads[player.id] = PendingUpload(
            filename=filename,
            expected_size=size,
            player_id=player.id
        )
        logger.info(f"Large file upload started: {filename} ({size} bytes)")

    async def handle_upload_data(self, player: 'Player', data: bytes):
        """
        Handle file upload data chunk.

        Args:
            player: Player uploading
            data: Data chunk
        """
        upload = self._uploads.get(player.id)
        if not upload:
            return

        upload.received_data.extend(data)

        if upload.complete:
            await self._finalize_upload(player, upload)

    async def handle_large_file_end(self, player: 'Player'):
        """
        Handle end of large file upload.

        Args:
            player: Player uploading
        """
        upload = self._uploads.get(player.id)
        if upload:
            await self._finalize_upload(player, upload)

    async def _finalize_upload(self, player: 'Player', upload: PendingUpload):
        """
        Finalize a file upload.

        Args:
            player: Player who uploaded
            upload: Upload information
        """
        try:
            # Determine target path
            file_path = self._get_upload_path(upload.filename)
            if not file_path:
                logger.error(f"Invalid upload path: {upload.filename}")
                return

            # Write file
            with open(file_path, 'wb') as f:
                f.write(upload.received_data)

            logger.info(f"File upload complete: {upload.filename} ({len(upload.received_data)} bytes)")

        except Exception as e:
            logger.error(f"Error finalizing upload {upload.filename}: {e}")

        finally:
            del self._uploads[player.id]

    def _get_upload_path(self, filename: str) -> Optional[Path]:
        """Get safe upload path for a filename."""
        if not filename or '\x00' in filename:
            return None

        relative = Path(filename.replace('\\', '/'))
        if relative.is_absolute() or '..' in relative.parts:
            return None

        base = self.base_path.resolve()
        candidate = (base / relative).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return None
        return candidate

    # =========================================================================
    # RC File Browser
    # =========================================================================

    def list_directory(self, path: str = "") -> List[FileInfo]:
        """
        List files in a directory.

        Args:
            path: Relative path from base

        Returns:
            List of FileInfo objects
        """
        files = []

        # Sanitize path
        path = path.replace('..', '').strip('/')
        dir_path = self.base_path / path if path else self.base_path

        if not dir_path.exists() or not dir_path.is_dir():
            return files

        try:
            for entry in sorted(dir_path.iterdir()):
                stat = entry.stat()
                files.append(FileInfo(
                    name=entry.name,
                    size=stat.st_size if entry.is_file() else 0,
                    is_directory=entry.is_dir(),
                    modified_time=stat.st_mtime
                ))
        except Exception as e:
            logger.error(f"Error listing directory {path}: {e}")

        return files

    def move_file(self, src: str, dst: str) -> bool:
        """
        Move/rename a file.

        Args:
            src: Source path
            dst: Destination path

        Returns:
            True if successful
        """
        try:
            src_path = self.base_path / src.strip('/')
            dst_path = self.base_path / dst.strip('/')

            if not src_path.exists():
                return False

            src_path.rename(dst_path)
            logger.info(f"Moved file: {src} -> {dst}")
            return True

        except Exception as e:
            logger.error(f"Error moving file {src} -> {dst}: {e}")
            return False

    def delete_file(self, path: str) -> bool:
        """
        Delete a file.

        Args:
            path: File path

        Returns:
            True if successful
        """
        try:
            file_path = self.base_path / path.strip('/')

            if not file_path.exists():
                return False

            if file_path.is_file():
                file_path.unlink()
                logger.info(f"Deleted file: {path}")
                return True

            return False

        except Exception as e:
            logger.error(f"Error deleting file {path}: {e}")
            return False

    def delete_folder(self, path: str) -> bool:
        """
        Delete a folder.

        Args:
            path: Folder path

        Returns:
            True if successful
        """
        try:
            folder_path = self.base_path / path.strip('/')

            if not folder_path.exists() or not folder_path.is_dir():
                return False

            # Remove recursively
            import shutil
            shutil.rmtree(folder_path)
            logger.info(f"Deleted folder: {path}")
            return True

        except Exception as e:
            logger.error(f"Error deleting folder {path}: {e}")
            return False

    # =========================================================================
    # Utility Methods
    # =========================================================================

    # Folders a game client may read from by name. The reference binds the whole
    # `world/` tree recursively and answers PLI_WANTFILE / PLI_UPDATEFILE from
    # FileCategory::ALL, i.e. every regular file under it, looked up by file
    # name alone and case-insensitively (Server.cpp:491-530 loadFolderConfig,
    # FileSystem.cpp:76-116 bind, :442-454 infoi, Player.cpp:577 sendFile,
    # PlayerClientPackets.cpp:962). foldersconfig.txt only sorts those files
    # into categories; its patterns are relative to `world/`.
    # Our worlds also keep content in sibling folders of `world/` (the
    # `images/ gani/ sounds/` of the native layout, and `bodies/ heads/ swords/
    # shields/ hats/` that pyReborn's LocalWorld links beside it), so the
    # public roots are `world/` plus these names plus the first folder of every
    # foldersconfig.txt pattern, each searched recursively. Never public:
    # PRIVATE_DIRS, i.e. accounts/, config/, logs/, weapons/, npcs/,
    # scripts/ (the script SOURCE) and the other server-side folders, nor
    # serverflags.txt or anything outside the server folder.
    CLIENT_FILE_DIRS = (
        'world', 'levels', 'gani', 'ganis', 'images', 'sounds',
        'bodies', 'heads', 'swords', 'shields', 'hats', 'global')
    PRIVATE_DIRS = frozenset((
        'accounts', 'config', 'logs', 'weapons', 'npcs', 'scripts', 'guilds',
        'execscripts', 'translations', 'documents', 'snapshots', 'tools'))

    # Where PLI_PUTNPC looks for its script: FileCategory::FILE by bare name
    # (PlayerClientPackets.cpp:769), i.e. the world folder. The private
    # scripts/ folder is never read for a client-chosen name.
    NPC_SCRIPT_DIRS = ('world',)

    # A name missing from the index triggers a re-scan only if a public
    # directory changed since the last scan (a stat per known directory), and
    # at most this often, so a file added while the server runs is found
    # without a request flood re-walking the tree on the event loop.
    INDEX_RESCAN_SECONDS = 1.0
    # A directory modified this recently when it was scanned may take a further
    # change inside the same timestamp tick, so the next miss re-scans again.
    _MTIME_SETTLE_NS = 2_000_000_000

    @staticmethod
    def is_bare_filename(name) -> bool:
        """True for a plain file name: no separator, `..`, NUL, control
        character or leading dot."""
        if not isinstance(name, str) or not name or len(name) > 255:
            return False
        if name.startswith('.') or '..' in name:
            return False
        if '/' in name or '\\' in name:
            return False
        return not has_control_chars(name)

    # -- level files a script may write or remove -------------------------------
    #
    # GS1 `copylevel` / `deletelevel` take file names from script input. The
    # reference joins them to the level's folder unchecked (GS1Commands.cpp:
    # 1062-1074, 1107-1123 on origin/beta4); the confinement below is ours and
    # the reference has none. A name is accepted only when it is a bare file
    # name (is_bare_filename: no separator, `..`, NUL or other control
    # character, leading dot; an absolute path has a separator) carrying a
    # level suffix, and the file lies inside the world's level folder after
    # every symlink is resolved. An existing file is only ever a regular file
    # (never a symlink, folder or device), so nothing but a level file is
    # overwritten or removed.

    @classmethod
    def is_level_suffix(cls, name: str) -> bool:
        """The suffix test the level index uses (LevelManager.level_paths):
        a level extension, compared case-insensitively."""
        return Path(name).suffix.lower() in cls.LEVEL_FILE_EXTENSIONS

    @staticmethod
    def _inside(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    @classmethod
    def confined_level_file(cls, levels_root, directory, name: str,
                            must_exist: bool) -> Tuple[Optional[Path], str]:
        """(path, '') for `name` in `directory` when every rule above holds,
        else (None, reason). With `must_exist` the file has to be there; without
        it a missing file is fine (a copy target)."""
        if not cls.is_bare_filename(name):
            return None, "not a plain file name"
        if not cls.is_level_suffix(name):
            return None, "no level suffix"
        try:
            root = Path(levels_root).resolve(strict=True)
            folder = Path(directory).resolve(strict=True)
        except (OSError, RuntimeError):
            return None, "level folder missing"
        if not cls._inside(folder, root) or not folder.is_dir():
            return None, "folder outside the level folder"
        candidate = Path(directory) / name
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            info = None
        except OSError:
            return None, "cannot stat"
        if info is None:
            if must_exist:
                return None, "no such file"
        elif not stat.S_ISREG(info.st_mode):
            return None, "existing entry is not a regular file"
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError):
            return None, "cannot resolve"
        if resolved.parent != folder or not cls._inside(resolved, root):
            return None, "resolves outside the level folder"
        return candidate, ""

    @classmethod
    def confined_level_source(cls, levels_root, path) -> Tuple[Optional[Path], str]:
        """(path, '') when an indexed level file may be read for a copy: a
        level suffix, and it resolves to a regular file inside the level
        folder (a symlink to another level there is fine)."""
        path = Path(path)
        if not cls.is_level_suffix(path.name):
            return None, "no level suffix"
        try:
            root = Path(levels_root).resolve(strict=True)
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return None, "no such file"
        if not cls._inside(resolved, root) or not resolved.is_file():
            return None, "resolves outside the level folder"
        return path, ""

    # -- foldersconfig.txt ------------------------------------------------------
    #
    # Server.cpp:497-512 files every pattern under `world/`, so a pattern can
    # never name a folder outside it. Here a pattern's first folder becomes a
    # sibling public root (see above), so it is held to what a world can
    # legitimately hold: a CLIENT_FILE_DIRS name or a folder that exists under
    # `world/`, never a dot-folder or a PRIVATE_DIRS name, and never a folder
    # that resolves outside the server folder. The same checks gate the RC
    # set (rc.py) and every read of the file, which may be hand-edited.
    FOLDERS_CONFIG_MAX_LINES = 1024
    FOLDERS_CONFIG_MAX_LINE = 1024
    # The file is split on '\n' only. A line still holding another character
    # str.splitlines() breaks on, or any other C0/C1 control, is dropped whole:
    # a later reader must never see two lines where this one saw one.
    _FOLDERS_CONFIG_BAD_CHARS = re.compile('[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]')
    _folders_config_cache: Optional[tuple] = None

    @staticmethod
    def split_folders_config_line(line: str) -> Optional[Tuple[str, str]]:
        """(lowercase category, glob) of one line, None for a blank or
        comment-only line. `#` starts a comment (Server.cpp:491-494)."""
        body = line.split('#', 1)[0].strip(' \t')
        if not body:
            return None
        parts = re.split('[ \t]+', body, maxsplit=1)
        glob = parts[1].strip(' \t').replace('\\', '/') if len(parts) > 1 else ''
        return parts[0].lower(), glob

    def _folders_config_first_allowed(self, first: str) -> bool:
        """A pattern's first folder is either a CLIENT_FILE_DIRS name or a
        folder that exists inside `world/` (where the reference files every
        pattern, Server.cpp:497-512)."""
        if not first or first.startswith('.'):
            return False
        if first.lower() in {name.lower() for name in self.CLIENT_FILE_DIRS}:
            return True
        world = self.base_path / 'world'
        try:
            if not (world / first).is_dir():
                return False
            (world / first).resolve().relative_to(world.resolve())
        except (OSError, ValueError, RuntimeError):
            return False
        return True

    def _folders_config_root(self, first: str) -> Optional[Path]:
        """The sibling public root a pattern's first folder names, or None.
        On top of `_folders_config_first_allowed`: never a PRIVATE_DIRS name
        (a `npcs/*` line still sorts `world/npcs`), and never a folder that
        resolves outside the server folder."""
        if (set(first) & set('*?[') or not self._folders_config_first_allowed(first)
                or first.lower() in self.PRIVATE_DIRS):
            return None
        root = self.base_path / first
        if first.lower() in {name.lower() for name in self.CLIENT_FILE_DIRS}:
            # Public whatever the config says; these may be links to shared
            # asset folders (pyReborn's LocalWorld), so no containment check.
            return root
        try:
            root.resolve().relative_to(self.base_path.resolve())
        except (OSError, ValueError, RuntimeError):
            return None
        return root

    def folders_config_glob_allowed(self, glob: str) -> bool:
        """Whether a foldersconfig.txt pattern stays inside the folders a
        client may already read: no absolute path, drive, dot segment (`.`,
        `..`, `.git`), and a first folder `_folders_config_first_allowed`
        accepts. A pattern with no folder (`*.png`) or a wildcard first
        segment names `world/` itself and adds no root."""
        if glob.startswith('/') or ':' in glob:
            return False
        segments = glob.split('/')
        if any(segment.startswith('.') for segment in segments):
            return False
        if len(segments) == 1 or set(segments[0]) & set('*?['):
            return True
        return self._folders_config_first_allowed(segments[0])

    def folders_config_line_allowed(self, line: str) -> bool:
        if (len(line) > self.FOLDERS_CONFIG_MAX_LINE
                or self._FOLDERS_CONFIG_BAD_CHARS.search(line)):
            return False
        parsed = self.split_folders_config_line(line)
        return parsed is None or self.folders_config_glob_allowed(parsed[1])

    def folders_config_path(self) -> Path:
        return self.base_path / 'config' / 'foldersconfig.txt'

    def folders_config_entries(self) -> List[Tuple[str, str]]:
        """(category, glob) of every allowed foldersconfig.txt line.

        Parsed once per version of the file, keyed on its (mtime_ns, size,
        inode); `invalidate_folders_config` drops the cached copy. With
        `nofoldersconfig = true` the file is not loaded at all (Server.cpp:
        769-774), so there are no entries.
        """
        if self._nofoldersconfig():
            return []
        path = self.folders_config_path()
        try:
            info = os.stat(path)
        except OSError:
            self._folders_config_cache = None
            return []
        key = (info.st_mtime_ns, info.st_size, info.st_ino)
        cached = self._folders_config_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            with open(path, 'rb') as stream:
                text = stream.read(self.FOLDERS_CONFIG_MAX_LINES
                                   * (self.FOLDERS_CONFIG_MAX_LINE + 1)).decode('latin-1')
        except OSError:
            return []
        entries: List[Tuple[str, str]] = []
        for line in text.split('\n')[:self.FOLDERS_CONFIG_MAX_LINES]:
            if line.endswith('\r'):
                line = line[:-1]
            if not self.folders_config_line_allowed(line):
                continue
            parsed = self.split_folders_config_line(line)
            if parsed is not None:
                entries.append(parsed)
        self._folders_config_cache = (key, entries)
        return entries

    def invalidate_folders_config(self):
        """Forget the parsed foldersconfig.txt and the public index built from
        it, so a narrowed config stops serving its old roots at once."""
        self._folders_config_cache = None
        self._public_index = {}
        self._public_signature = None
        self._public_index_time = float('-inf')
        self._miss_cache = set()

    def _folders_config_dirs(self) -> List[str]:
        """First folder of each allowed foldersconfig.txt pattern
        (`heads/*` -> heads). A glob with no folder names `world/` itself."""
        names: List[str] = []
        for _category, glob in self.folders_config_entries():
            if '/' not in glob:
                continue
            first = glob.split('/', 1)[0].strip()
            if (first not in names
                    and self._folders_config_root(first) is not None):
                names.append(first)
        return names

    # -- nofoldersconfig / sharefolder ---------------------------------------
    #
    # Server.cpp:769-774 picks one of two world file systems. `nofoldersconfig
    # = false` (the default) loads foldersconfig.txt and binds `world` only;
    # `sharefolder` is ignored (:482-522). `true` skips foldersconfig.txt and
    # binds `world` plus every comma-separated `sharefolder` entry (:471-480).
    # Here the CLIENT_FILE_DIRS stay public either way; `true` swaps the
    # foldersconfig-derived roots for the share folders. The reference binds
    # each entry relative to its working directory and creates it if missing
    # (FileSystem.cpp:76-116); a share folder here is relative to the server
    # folder and must already exist, and is refused if it is absolute, has a
    # dot segment, names a PRIVATE_DIRS folder, or resolves (after links)
    # outside the server folder or to the server folder itself.
    MAX_SHARE_FOLDERS = 32

    def _server_config(self):
        return getattr(self.server, 'config', None)

    def _nofoldersconfig(self) -> bool:
        return getattr(self._server_config(), 'nofoldersconfig', False) is True

    def _sharefolder_option(self) -> Tuple[str, ...]:
        value = getattr(self._server_config(), 'sharefolder', None) or ()
        if isinstance(value, str):
            value = value.split(',')
        return tuple(str(entry) for entry in value)

    def _check_folder_options(self):
        """Drop the public index when nofoldersconfig/sharefolder changed
        since it was built (RC_SERVEROPTIONSSET sets them on the live config,
        rc.py _apply_server_options)."""
        current = (self._nofoldersconfig(), self._sharefolder_option(),
                   active_world3d(self.server) is not None)
        if current != self._folder_options:
            if self._folder_options is not None:
                self.invalidate_folders_config()
            self._folder_options = current
            self.share_dirs(log=True)

    def share_dir_allowed(self, entry: str) -> Optional[Path]:
        """The folder a `sharefolder` entry names, or None if refused."""
        if not isinstance(entry, str):
            return None
        entry = entry.strip().replace('\\', '/').rstrip('/')
        if (not entry or len(entry) > 255 or entry.startswith('/')
                or ':' in entry or has_control_chars(entry)):
            return None
        segments = entry.split('/')
        if any(not segment or segment.startswith('.') for segment in segments):
            return None
        if segments[0].lower() in self.PRIVATE_DIRS:
            return None
        root = self.base_path / entry
        try:
            base = self.base_path.resolve()
            resolved = root.resolve(strict=True)
            relative = resolved.relative_to(base)
        except (OSError, ValueError, RuntimeError):
            return None
        if not relative.parts or relative.parts[0].lower() in self.PRIVATE_DIRS:
            return None
        if not resolved.is_dir():
            return None
        return root

    def share_dirs(self, log: bool = False) -> List[Path]:
        """Allowed `sharefolder` folders; empty unless `nofoldersconfig`."""
        if not self._nofoldersconfig():
            return []
        roots: List[Path] = []
        for entry in self._sharefolder_option()[:self.MAX_SHARE_FOLDERS]:
            root = self.share_dir_allowed(entry)
            if root is None:
                if log and entry.strip():
                    logger.warning("sharefolder entry refused: %r", entry)
                continue
            if root not in roots:
                roots.append(root)
        return roots

    def public_dirs(self) -> List[Path]:
        """Existing public root folders, in search order (`world/` first)."""
        self._check_folder_options()
        names = list(self.CLIENT_FILE_DIRS)
        names += [n for n in self._folders_config_dirs() if n not in names]
        roots = []
        for name in names:
            if name.lower() in self.PRIVATE_DIRS:
                continue
            root = self.base_path / name
            if root.is_dir():
                roots.append(root)
        if active_world3d(self.server) is not None:
            # Our 3D extension: the generated textures and shapes of the example world live
            # here, public only while the 3D side runs (a 2D-only server never serves them).
            root = self.base_path / self.ASSETS_3D_DIR
            if root.is_dir() and root not in roots:
                roots.append(root)
        roots += [root for root in self.share_dirs() if root not in roots]
        return roots

    def _rebuild_public_index(self) -> Dict[str, List[Path]]:
        """Walk every public root and key each regular file by lowercase name."""
        index: Dict[str, List[Path]] = {}
        roots = self.public_dirs()
        mtimes: Dict[str, int] = {}
        scan_start = time.time_ns()
        for root in roots:
            try:
                resolved_root = root.resolve()
            except OSError:
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                try:
                    # Before this directory's files are classified, so a change
                    # after the listing shows up as a newer mtime next time.
                    mtimes[dirpath] = os.stat(dirpath).st_mtime_ns
                except OSError:
                    pass
                dirnames.sort()
                for filename in sorted(filenames):
                    if not self.is_bare_filename(filename):
                        continue
                    path = Path(dirpath) / filename
                    try:
                        if not path.is_file():
                            continue
                        path.resolve().relative_to(resolved_root)
                    except (OSError, ValueError):
                        continue    # a link leaving the folder
                    index.setdefault(filename.lower(), []).append(path)
        self._public_index = index
        self._public_signature = (tuple(roots), mtimes)
        self._public_signature_racy = any(
            scan_start - m < self._MTIME_SETTLE_NS for m in mtimes.values())
        self._public_index_time = time.monotonic()
        self._miss_cache = set()
        return index

    def _public_tree_changed(self) -> bool:
        """Whether a public folder was added, removed or modified since the
        last scan. Adding, removing or renaming an entry bumps its directory's
        mtime (a new subfolder bumps its parent's), so a stat of each directory
        the scan saw is enough; no file is opened or resolved."""
        if self._public_signature is None or self._public_signature_racy:
            return True
        roots, mtimes = self._public_signature
        if tuple(self.public_dirs()) != roots:
            return True
        for dirpath, mtime in mtimes.items():
            try:
                if os.stat(dirpath).st_mtime_ns != mtime:
                    return True
            except OSError:
                return True
        return False

    def _lookup_public(self, filename: str) -> Optional[Path]:
        candidates = self._public_index.get(filename.lower(), ())
        for path in candidates:
            if path.name == filename and path.is_file():
                return path
        for path in candidates:
            if path.is_file():
                return path
        return None

    def _find_file(self, filename: str, dirs=None,
                   strict: bool = False) -> Optional[Path]:
        """Resolve a client-supplied file name to a file inside a public folder.

        The name is reduced to its final component (the reference does the
        same, Player.cpp:577) unless `strict`, in which case anything that is
        not already a bare name is refused. By default every public root
        (`public_dirs`) is searched recursively and case-insensitively, with an
        exact-case match preferred; the server root, a full relative path,
        accounts/, config/, weapons/ and serverflags.txt cannot be reached. A
        symlink leaving its folder is refused. With `dirs`, only those folders
        directly under base_path are searched, non-recursively (PLI_PUTNPC).
        """
        if not isinstance(filename, str):
            return None
        if not strict:
            filename = filename.replace('\\', '/').rsplit('/', 1)[-1]
        if not self.is_bare_filename(filename):
            return None

        if dirs is not None:
            for dirname in dirs:
                directory = self.base_path / dirname
                file_path = directory / filename
                try:
                    if not file_path.is_file():
                        continue
                    file_path.resolve().relative_to(directory.resolve())
                except (OSError, ValueError):
                    continue
                return file_path
            return None

        self._check_folder_options()
        found = self._lookup_public(filename)
        if found is None and self._maybe_rescan():
            found = self._lookup_public(filename)
        return found

    MAX_MISS_CACHE = 4096

    def _maybe_rescan(self) -> bool:
        """After a miss: re-scan if a public folder changed, checking at most
        once per INDEX_RESCAN_SECONDS. True when the index was rebuilt.

        `_public_index_time` is when the index was last known current: a
        check that finds nothing changed moves it forward too, so a flood of
        misses costs one tree check per window, not one per miss."""
        now = time.monotonic()
        if now - self._public_index_time < self.INDEX_RESCAN_SECONDS:
            return False
        if not self._public_tree_changed():
            self._public_index_time = now
            return False
        self._rebuild_public_index()
        return True

    def public_candidates(self, names) -> Dict[str, List[Path]]:
        """Index entries for many bare names at once, for the caller to
        validate off the event loop (exact name, still a regular file).

        At most one tree-change check runs per call (and per
        INDEX_RESCAN_SECONDS); names that missed in the current index are
        remembered until it changes. A name that is not bare gets [].
        """
        self._check_folder_options()
        result: Dict[str, List[Path]] = {}
        pending = []
        for name in names:
            if not self.is_bare_filename(name):
                result[name] = []
                continue
            key = name.lower()
            candidates = (None if key in self._miss_cache
                          else self._public_index.get(key))
            if candidates:
                result[name] = list(candidates)
            else:
                pending.append(name)
        if pending and self._maybe_rescan():
            still = []
            for name in pending:
                candidates = self._public_index.get(name.lower())
                if candidates:
                    result[name] = list(candidates)
                else:
                    still.append(name)
            pending = still
        for name in pending:
            result[name] = []
            if len(self._miss_cache) < self.MAX_MISS_CACHE:
                self._miss_cache.add(name.lower())
        return result

    def _calculate_checksum(self, file_path: Path) -> int:
        """
        Calculate CRC32 checksum of a file.

        Args:
            file_path: Path to file

        Returns:
            CRC32 checksum
        """
        try:
            with open(file_path, 'rb') as f:
                return zlib.crc32(f.read()) & 0xFFFFFFFF
        except Exception:
            return 0

    def file_exists(self, filename: str) -> bool:
        """Check if a file exists."""
        return self._find_file(filename) is not None

    def get_file_size(self, filename: str) -> int:
        """Get the size of a file."""
        file_path = self._find_file(filename)
        if file_path:
            return file_path.stat().st_size
        return 0

    def read_file(self, filename: str) -> Optional[bytes]:
        """
        Read a file's contents.

        Args:
            filename: Filename to read

        Returns:
            File contents, or None if not found
        """
        file_path = self._find_file(filename)
        if not file_path:
            return None

        try:
            with open(file_path, 'rb') as f:
                return f.read()
        except Exception as e:
            logger.error(f"Error reading file {filename}: {e}")
            return None

    def write_file(self, filename: str, data: bytes) -> bool:
        """
        Write data to a file.

        Args:
            filename: Filename to write
            data: Data to write

        Returns:
            True if successful
        """
        file_path = self._get_upload_path(filename)
        if not file_path:
            return False

        try:
            with open(file_path, 'wb') as f:
                f.write(data)
        except Exception as e:
            logger.error(f"Error writing file {filename}: {e}")
            return False
        # A new name must be findable at once, not after the next rescan
        # window: the next miss re-scans (and the stale misses go).
        self._public_signature = None
        self._public_index_time = float('-inf')
        self._miss_cache = set()
        # The reference learns of the change from its file watcher; RC
        # uploads are the only writer here (Server.Init.cpp:460-487).
        self._schedule_modified(file_path)
        return True

    async def send_file(self, player: 'Player', filename: str):
        """
        Send a file to a player.

        Args:
            player: Player to send to
            filename: File to send
        """
        if await self.refuse_level_file(player, filename):
            return
        file_path = self._find_file(filename)
        if not file_path:
            packet = build_file_send_failed(self.failure_file_name(filename))
            await player.send_raw(packet)
            return

        file_size = file_path.stat().st_size
        if file_size > self.large_file_threshold:
            await self._send_large_file(player, filename, file_path)
        else:
            await self._send_file(player, filename, file_path)
