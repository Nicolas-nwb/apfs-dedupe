#!/usr/bin/env python3
"""Déduplication prudente de fichiers identiques avec les clones APFS.

Ce programme ne crée jamais de hard links. En mode ``apply``, il remplace une
copie par un clone APFS vérifié, en conservant la copie précédente jusqu'à la
vérification finale. Il est volontairement conservateur : tout cas ambigu est
ignoré ou fait échouer l'opération.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import signal
import shutil
import stat
import struct
import subprocess
import sys
import time
import uuid
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence, TextIO, TypeVar


PROGRAM = "apfs-dedupe"
VERSION = "1.0.1"
CHUNK_SIZE = 1024 * 1024
COPYFILE_METADATA = 0x0007
RENAME_SWAP = 0x00000002
F_GETPATH = 50
F_GETPATH_BUFFER_SIZE = 1024
AT_FDCWD = -2
ATTR_BIT_MAP_COUNT = 5
ATTR_CMN_CRTIME = 0x00000200
ATTR_CMNEXT_CLONEID = 0x00000100
ATTR_CMNEXT_EXT_FLAGS = 0x00000200
FSOPT_ATTR_CMN_EXTENDED = 0x00000020
EF_MAY_SHARE_BLOCKS = 0x00000001
EF_IS_SPARSE = 0x00000010
EF_SHARES_ALL_BLOCKS = 0x00000040
SF_DATALESS = 0x40000000
DEFAULT_STATE_DIRECTORY = ".apfs-dedupe-state"
TEMP_MARKER = ".apfs-dedupe-"
COMPRESSED_XATTR = "com.apple.decmpfs"
PROVENANCE_XATTR = "com.apple.provenance"
CODE_SIGNING_XATTR_PREFIX = "com.apple.cs."
XATTR_NOFOLLOW = 0x0001
XATTR_SHOWCOMPRESSION = 0x0020
PROGRESS_UPDATE_INTERVAL_SECONDS = 0.2
PROGRESS_NON_INTERACTIVE_STEP = 250
MAX_SCAN_WORKERS = 8
DEFAULT_SCAN_WORKERS = 1
MAX_APPLY_SKIP_REASON_CATEGORIES = 2
EXECUTABLE_HEADER_SIZE = 8
CODE_BUNDLE_SUFFIXES = frozenset(
    {
        ".app",
        ".appex",
        ".bundle",
        ".dext",
        ".framework",
        ".kext",
        ".mdimporter",
        ".plugin",
        ".systemextension",
        ".xcframework",
        ".xpc",
    }
)
NATIVE_LIBRARY_SUFFIXES = frozenset({".a", ".dll", ".dylib", ".lib", ".lo", ".node", ".o", ".so"})
MACHO_MAGICS = frozenset(
    {
        bytes.fromhex("feedface"),
        bytes.fromhex("cefaedfe"),
        bytes.fromhex("feedfacf"),
        bytes.fromhex("cffaedfe"),
        bytes.fromhex("cafebabe"),
        bytes.fromhex("bebafeca"),
        bytes.fromhex("cafebabf"),
        bytes.fromhex("bfbafeca"),
    }
)


Task = TypeVar("Task")
TaskResult = TypeVar("TaskResult")


class ConsoleProgress:
    """Affiche l'avancement sur stderr sans altérer la sortie JSON standard."""

    def __init__(self, stream: TextIO | None = None, interactive: bool | None = None) -> None:
        self.stream = sys.stderr if stream is None else stream
        self.interactive = self.stream.isatty() if interactive is None else interactive
        self._live_line = False
        self._live_width = 0
        self._last_update_at = 0.0

    def _write_line(self, message: str) -> None:
        self.stream.write(f"{PROGRAM}: {message}\n")
        self.stream.flush()

    def _render_live(self, message: str) -> None:
        line = f"{PROGRAM}: {message}"
        padding = " " * max(0, self._live_width - len(line))
        self.stream.write(f"\r{line}{padding}")
        self.stream.flush()
        self._live_line = True
        self._live_width = len(line)

    def finish(self) -> None:
        if self._live_line:
            self.stream.write("\n")
            self.stream.flush()
            self._live_line = False
            self._live_width = 0

    def phase(self, message: str) -> None:
        self.finish()
        self._write_line(message)

    def update(
        self,
        label: str,
        current: int,
        total: int | None = None,
        detail: str | None = None,
    ) -> None:
        if total is None:
            message = f"{label}: {current} items"
        else:
            percentage = current * 100 // total if total else 100
            message = f"{label}: {current}/{total} ({percentage}%)"
        if detail:
            message += f"; {detail}"

        if self.interactive:
            now = time.monotonic()
            if current not in {1, total} and now - self._last_update_at < PROGRESS_UPDATE_INTERVAL_SECONDS:
                return
            self._render_live(message)
            self._last_update_at = now
            return

        if total is None:
            if current % PROGRESS_NON_INTERACTIVE_STEP:
                return
        elif current not in {1, total} and current % PROGRESS_NON_INTERACTIVE_STEP:
            return
        self.phase(message)


class DedupeError(RuntimeError):
    """Erreur qui impose de ne pas modifier davantage l'arborescence."""


class UnsafeTransactionError(DedupeError):
    """Échec laissant l'arborescence dans un état incohérent : arrêt immédiat.

    Contrairement à ``DedupeError`` (transaction annulée proprement, cible intacte
    ou restaurée), cette erreur signale qu'un fichier temporaire a été conservé
    et qu'aucune reprise automatique n'est possible. Elle reste fatale pour
    ``apply`` : on ne continue pas au risque de perdre des données.
    """


@dataclass(frozen=True)
class FileIdentity:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    nlink: int


@dataclass(frozen=True)
class FileRecord:
    path: Path
    identity: FileIdentity
    digest: str


@dataclass(frozen=True)
class MetadataSnapshot:
    mode: int
    uid: int
    gid: int
    flags: int
    atime_ns: int
    mtime_ns: int
    birthtime_ns: int
    xattrs: tuple[tuple[str, str], ...]
    acl_and_flags_listing: str


class MetadataMismatchError(DedupeError):
    """Métadonnées réellement différentes après une étape de transaction."""

    def __init__(self, path: Path, expected: MetadataSnapshot, actual: MetadataSnapshot) -> None:
        self.path = path
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Target metadata could not be preserved ({metadata_difference(expected, actual)}): {path}"
        )


class ProvenancePreflightError(DedupeError):
    """Refus pré-bascule dont l'unique divergence est com.apple.provenance."""


@dataclass
class ScanResult:
    roots: list[Path]
    root_device: int
    groups: list[list[FileRecord]]
    skipped: Counter[str]
    errors: list[str]
    eligible_files: int

    @property
    def logical_savings(self) -> int:
        return sum(record.identity.size for group in self.groups for record in group[1:])


class AttrList(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


class Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


def require_macos() -> None:
    if sys.platform != "darwin":
        raise DedupeError(f"{PROGRAM} requires macOS and an APFS volume.")


LIBC = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True) if sys.platform == "darwin" else None

if LIBC is not None:
    LIBC.fclonefileat.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    LIBC.fclonefileat.restype = ctypes.c_int
    LIBC.copyfile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint32]
    LIBC.copyfile.restype = ctypes.c_int
    LIBC.renameatx_np.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    LIBC.renameatx_np.restype = ctypes.c_int
    LIBC.getattrlist.argtypes = [ctypes.c_char_p, ctypes.POINTER(AttrList), ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong]
    LIBC.getattrlist.restype = ctypes.c_int
    LIBC.fgetattrlist.argtypes = [ctypes.c_int, ctypes.POINTER(AttrList), ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint]
    LIBC.fgetattrlist.restype = ctypes.c_int
    LIBC.setattrlist.argtypes = [ctypes.c_char_p, ctypes.POINTER(AttrList), ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong]
    LIBC.setattrlist.restype = ctypes.c_int
    LIBC.listxattr.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    LIBC.listxattr.restype = ctypes.c_ssize_t
    LIBC.getxattr.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    ]
    LIBC.getxattr.restype = ctypes.c_ssize_t
    LIBC.setxattr.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    ]
    LIBC.setxattr.restype = ctypes.c_int


def raise_errno(operation: str) -> None:
    error_number = ctypes.get_errno()
    raise OSError(error_number, f"{operation}: {os.strerror(error_number)}")


def ns(value: float | int) -> int:
    return int(value * 1_000_000_000)


def birthtime_ns(file_stat: os.stat_result) -> int:
    value = getattr(file_stat, "st_birthtime_ns", None)
    return int(value) if value is not None else ns(getattr(file_stat, "st_birthtime", 0))


def identity_from_stat(file_stat: os.stat_result) -> FileIdentity:
    return FileIdentity(
        device=file_stat.st_dev,
        inode=file_stat.st_ino,
        size=file_stat.st_size,
        mtime_ns=file_stat.st_mtime_ns,
        ctime_ns=file_stat.st_ctime_ns,
        nlink=file_stat.st_nlink,
    )


def lstat_regular(path: Path) -> os.stat_result:
    file_stat = path.lstat()
    if not stat.S_ISREG(file_stat.st_mode):
        raise DedupeError(f"Not a regular file: {path}")
    return file_stat


def validate_root(root: Path) -> os.stat_result:
    if has_ambiguous_path_component(root):
        raise DedupeError(f"The target folder contains an ambiguous path component: {root}")
    try:
        root_stat = root.lstat()
    except OSError as exc:
        raise DedupeError(f"Cannot access target folder {root}: {exc}") from exc
    if not stat.S_ISDIR(root_stat.st_mode):
        raise DedupeError(f"The target must be a real folder: {root}")
    return root_stat


def normalize_roots(targets: Sequence[Path]) -> tuple[list[Path], list[Path]]:
    """Retourne (roots, dropped_contained).

    ``roots`` contient les chemins absolus, ordre utilisateur conservé, doublons et
    chemins contenus dans un autre supprimés. ``dropped_contained`` liste les chemins
    ignorés parce qu'englobés par une autre racine. Lève ``DedupeError`` si la liste
    est vide, si un chemin n'est pas un répertoire réel, ou si les racines ne sont pas
    toutes sur le même ``st_dev`` (les clones APFS sont intra-volume).
    """
    if not targets:
        raise DedupeError("At least one target folder is required.")
    roots_abs: list[Path] = []
    seen: set[str] = set()
    for target in targets:
        absolute = Path(target).absolute()
        key = str(absolute)
        if key not in seen:
            seen.add(key)
            roots_abs.append(absolute)
    devices: set[int] = set()
    for root in roots_abs:
        root_stat = validate_root(root)
        devices.add(root_stat.st_dev)
    if len(devices) > 1:
        raise DedupeError(
            f"All target folders must be on the same APFS volume: "
            f"{', '.join(str(root) for root in roots_abs)}"
        )
    # Containment-union : tout chemin contenu dans un autre est ignoré.
    kept: list[Path] = []
    dropped: list[Path] = []
    for index, candidate in enumerate(roots_abs):
        if any(
            index != other_index and is_within(candidate, roots_abs[other_index])
            for other_index in range(len(roots_abs))
        ):
            dropped.append(candidate)
        else:
            kept.append(candidate)
    return kept, dropped


def nofollow_open(path: Path) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return os.open(path, flags)


def directory_open_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )


def open_directory(path: Path) -> int:
    file_descriptor = os.open(path, directory_open_flags())
    if not stat.S_ISDIR(os.fstat(file_descriptor).st_mode):
        os.close(file_descriptor)
        raise DedupeError(f"Not a real folder: {path}")
    return file_descriptor


def open_regular_at(directory_fd: int, name: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    file_descriptor = os.open(name, flags, dir_fd=directory_fd)
    if not stat.S_ISREG(os.fstat(file_descriptor).st_mode):
        os.close(file_descriptor)
        raise DedupeError(f"Not a regular file: {name}")
    return file_descriptor


def file_descriptor_path(file_descriptor: int) -> Path:
    """Retourne le chemin courant du vnode ouvert sur macOS."""
    try:
        buffer = bytearray(F_GETPATH_BUFFER_SIZE)
        result = fcntl.fcntl(file_descriptor, F_GETPATH, buffer)
    except OSError as exc:
        raise DedupeError(f"Cannot resolve open file descriptor {file_descriptor}: {exc}") from exc
    encoded = bytes(result).split(b"\0", 1)[0]
    if not encoded:
        raise DedupeError(f"Empty path for open file descriptor {file_descriptor}")
    return Path(os.fsdecode(encoded))


def file_descriptor_matches_path(file_descriptor: int, path: Path) -> bool:
    try:
        return identity_from_stat(os.fstat(file_descriptor)) == identity_from_stat(
            lstat_regular(path)
        )
    except (DedupeError, OSError):
        return False


def named_file_matches_descriptor(directory_fd: int, name: str, file_descriptor: int) -> bool:
    try:
        named = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        return identity_from_stat(named) == identity_from_stat(os.fstat(file_descriptor))
    except OSError:
        return False


def directory_matches_path(directory_fd: int, path: Path) -> bool:
    try:
        opened = os.fstat(directory_fd)
        current = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(opened.st_mode)
        and stat.S_ISDIR(current.st_mode)
        and (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino)
    )


def stable_digest_fd(file_descriptor: int, display_path: Path) -> tuple[str, FileIdentity]:
    """Hache un fichier déjà ouvert sans dépendre de son chemin."""
    before = os.fstat(file_descriptor)
    if not stat.S_ISREG(before.st_mode):
        raise DedupeError(f"Not a regular file: {display_path}")
    hasher = hashlib.sha256()
    offset = 0
    while True:
        block = os.pread(file_descriptor, CHUNK_SIZE, offset)
        if not block:
            break
        hasher.update(block)
        offset += len(block)
    after = os.fstat(file_descriptor)
    before_identity = identity_from_stat(before)
    after_identity = identity_from_stat(after)
    if before_identity != after_identity:
        raise DedupeError(f"File changed while it was being read: {display_path}")
    return hasher.hexdigest(), before_identity


def stable_digest(path: Path) -> tuple[str, FileIdentity]:
    """Retourne SHA-256 et identité seulement si le fichier est resté stable."""
    fd = nofollow_open(path)
    try:
        return stable_digest_fd(fd, path)
    finally:
        os.close(fd)


def files_equal(left: Path, right: Path) -> bool:
    """Comparaison intégrale, sans faire confiance au seul hash."""
    left_fd = nofollow_open(left)
    right_fd = nofollow_open(right)
    try:
        left_before = identity_from_stat(os.fstat(left_fd))
        right_before = identity_from_stat(os.fstat(right_fd))
        if left_before.size != right_before.size:
            return False
        while True:
            left_block = os.read(left_fd, CHUNK_SIZE)
            right_block = os.read(right_fd, CHUNK_SIZE)
            if left_block != right_block:
                return False
            if not left_block:
                break
        return (
            identity_from_stat(os.fstat(left_fd)) == left_before
            and identity_from_stat(os.fstat(right_fd)) == right_before
        )
    finally:
        os.close(left_fd)
        os.close(right_fd)


def ordered_parallel_map(
    tasks: Iterable[Task],
    worker: Callable[[Task], TaskResult],
    workers: int,
) -> Iterator[TaskResult]:
    """Exécute au plus ``workers`` lectures et restitue l'ordre d'entrée."""
    if workers == 1:
        yield from map(worker, tasks)
        return

    iterator = iter(tasks)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=PROGRAM) as executor:
        futures = deque()
        for _ in range(workers):
            try:
                futures.append(executor.submit(worker, next(iterator)))
            except StopIteration:
                break
        while futures:
            future = futures.popleft()
            yield future.result()
            try:
                futures.append(executor.submit(worker, next(iterator)))
            except StopIteration:
                pass


def digest_scan_file(
    task: tuple[int, Path],
) -> tuple[int, Path, str | None, FileIdentity | None, str | None]:
    """Lit un candidat sans modifier l'état partagé du scan."""
    size, path = task
    try:
        digest, identity = stable_digest(path)
    except (DedupeError, OSError) as exc:
        return size, path, None, None, str(exc)
    return size, path, digest, identity, None


def compare_scan_files(
    task: tuple[int, FileRecord, FileRecord],
) -> tuple[int, FileRecord, bool | None, str | None]:
    """Compare une paire sans modifier l'état partagé du scan."""
    group_index, source, target = task
    try:
        return group_index, target, files_equal(source.path, target.path), None
    except (DedupeError, OSError) as exc:
        return group_index, target, None, str(exc)


def list_xattrs(path: Path) -> list[str]:
    """Liste les xattrs via libSystem.

    Le Python officiel macOS n'expose pas les fonctions ``os.*xattr``. Le
    passage direct par libSystem évite donc une dépendance et permet d'inclure
    explicitement l'attribut APFS de compression dans le contrôle de sûreté.
    """
    require_macos()
    assert LIBC is not None
    options = XATTR_NOFOLLOW | XATTR_SHOWCOMPRESSION
    length = LIBC.listxattr(os.fsencode(path), None, 0, options)
    if length < 0:
        raise_errno("listxattr")
    if length == 0:
        return []
    buffer = ctypes.create_string_buffer(length)
    actual_length = LIBC.listxattr(os.fsencode(path), buffer, length, options)
    if actual_length < 0:
        raise_errno("listxattr")
    names = [os.fsdecode(name) for name in buffer.raw[:actual_length].split(b"\0") if name]
    return sorted(names)


def get_xattr(path: Path, name: str) -> bytes:
    require_macos()
    assert LIBC is not None
    options = XATTR_NOFOLLOW | XATTR_SHOWCOMPRESSION
    length = LIBC.getxattr(os.fsencode(path), os.fsencode(name), None, 0, 0, options)
    if length < 0:
        raise_errno("getxattr")
    if length == 0:
        return b""
    buffer = ctypes.create_string_buffer(length)
    actual_length = LIBC.getxattr(
        os.fsencode(path), os.fsencode(name), buffer, length, 0, options
    )
    if actual_length < 0:
        raise_errno("getxattr")
    return buffer.raw[:actual_length]


def set_xattr(path: Path, name: str, value: bytes) -> None:
    require_macos()
    assert LIBC is not None
    data = ctypes.create_string_buffer(value, max(1, len(value)))
    result = LIBC.setxattr(
        os.fsencode(path),
        os.fsencode(name),
        data,
        len(value),
        0,
        XATTR_NOFOLLOW,
    )
    if result:
        raise_errno("setxattr")


def has_compressed_data(path: Path) -> bool:
    return COMPRESSED_XATTR in list_xattrs(path)


def extended_attribute(
    requested_attribute: int,
    operation: str,
    *,
    path: Path | None = None,
    file_descriptor: int | None = None,
) -> int:
    """Lit un attribut commun étendu, par chemin ou descripteur déjà ouvert."""
    require_macos()
    assert LIBC is not None
    if (path is None) == (file_descriptor is None):
        raise ValueError("Choose exactly one path or file descriptor")
    attributes = AttrList(ATTR_BIT_MAP_COUNT, 0, 0, 0, 0, 0, requested_attribute)
    buffer = ctypes.create_string_buffer(16)
    if path is not None:
        result = LIBC.getattrlist(
            os.fsencode(path),
            ctypes.byref(attributes),
            ctypes.byref(buffer),
            ctypes.sizeof(buffer),
            FSOPT_ATTR_CMN_EXTENDED,
        )
    else:
        assert file_descriptor is not None
        result = LIBC.fgetattrlist(
            file_descriptor,
            ctypes.byref(attributes),
            ctypes.byref(buffer),
            ctypes.sizeof(buffer),
            FSOPT_ATTR_CMN_EXTENDED,
        )
    if result:
        raise_errno(operation)
    returned_length = struct.unpack_from("I", buffer.raw, 0)[0]
    if returned_length < 12:
        location = str(path) if path is not None else f"fd {file_descriptor}"
        raise DedupeError(f"Incomplete getattrlist response for {location}")
    return struct.unpack_from("Q", buffer.raw, 4)[0]


def extended_flags(path: Path) -> int:
    """Retourne les flags étendus APFS, dont EF_IS_SPARSE."""
    return extended_attribute(
        ATTR_CMNEXT_EXT_FLAGS,
        "getattrlist(ATTR_CMNEXT_EXT_FLAGS)",
        path=path,
    )


def extended_flags_fd(file_descriptor: int) -> int:
    return extended_attribute(
        ATTR_CMNEXT_EXT_FLAGS,
        "fgetattrlist(ATTR_CMNEXT_EXT_FLAGS)",
        file_descriptor=file_descriptor,
    )


def is_sparse(path: Path, file_stat: os.stat_result) -> bool:
    # APFS peut déclarer tous les blocs logiques dans st_blocks. Le flag natif
    # est la seule source fiable pour décider de refuser un fichier sparse.
    if extended_flags(path) & EF_IS_SPARSE:
        return True
    return file_stat.st_size > 0 and file_stat.st_blocks * 512 < file_stat.st_size


def acl_and_flags_listing(path: Path) -> str:
    result = subprocess.run(
        ["/bin/ls", "-ldeO", str(path)],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        raise DedupeError(f"Cannot read ACL or flags for {path}: {result.stderr.strip()}")
    # La première ligne contient le chemin, différent pour le temporaire et la
    # cible. Les ACL proprement dites occupent les lignes suivantes ; les autres
    # métadonnées de la première ligne sont comparées nativement ci-dessous.
    return "\n".join(result.stdout.splitlines()[1:])


def xattr_fingerprint(path: Path) -> tuple[tuple[str, str], ...]:
    """Identifie les xattrs sans conserver ni afficher leurs valeurs."""
    return tuple(
        (name, hashlib.sha256(get_xattr(path, name)).hexdigest()) for name in list_xattrs(path)
    )


def metadata_snapshot(path: Path) -> MetadataSnapshot:
    file_stat = lstat_regular(path)
    return MetadataSnapshot(
        mode=stat.S_IMODE(file_stat.st_mode),
        uid=file_stat.st_uid,
        gid=file_stat.st_gid,
        flags=getattr(file_stat, "st_flags", 0),
        atime_ns=file_stat.st_atime_ns,
        mtime_ns=file_stat.st_mtime_ns,
        birthtime_ns=birthtime_ns(file_stat),
        xattrs=xattr_fingerprint(path),
        acl_and_flags_listing=acl_and_flags_listing(path),
    )


def restore_file_times(path: Path, expected: MetadataSnapshot) -> None:
    """Restaure les dates qu'une lecture de vérification peut avoir modifiées."""
    current = lstat_regular(path)
    if (
        current.st_atime_ns == expected.atime_ns
        and current.st_mtime_ns == expected.mtime_ns
    ):
        return
    try:
        os.utime(path, ns=(expected.atime_ns, expected.mtime_ns), follow_symlinks=False)
    except OSError as exc:
        raise DedupeError(f"Cannot restore timestamps for {path}: {exc}") from exc


def metadata_snapshot_fd(file_descriptor: int, path: Path) -> MetadataSnapshot:
    """Capture les métadonnées seulement si le chemin désigne encore le FD."""
    if not file_descriptor_matches_path(file_descriptor, path):
        raise DedupeError(f"Path no longer points to the open file: {path}")
    before = identity_from_stat(os.fstat(file_descriptor))
    snapshot = metadata_snapshot(path)
    after = identity_from_stat(os.fstat(file_descriptor))
    if before != after or not file_descriptor_matches_path(file_descriptor, path):
        raise DedupeError(f"File changed while metadata was being read: {path}")
    return snapshot


def restore_file_times_fd(
    file_descriptor: int,
    expected: MetadataSnapshot,
    display_path: Path,
) -> None:
    current = os.fstat(file_descriptor)
    if current.st_atime_ns == expected.atime_ns and current.st_mtime_ns == expected.mtime_ns:
        return
    try:
        os.utime(file_descriptor, ns=(expected.atime_ns, expected.mtime_ns))
    except OSError as exc:
        raise DedupeError(f"Cannot restore timestamps for {display_path}: {exc}") from exc


def metadata_difference(expected: MetadataSnapshot, actual: MetadataSnapshot) -> str:
    """Décrit sans valeur sensible les métadonnées qui divergent."""
    differences: list[str] = []
    for name in ("mode", "uid", "gid", "flags", "atime_ns", "mtime_ns", "birthtime_ns"):
        if getattr(expected, name) != getattr(actual, name):
            differences.append(name)
    if expected.xattrs != actual.xattrs:
        expected_names = {name for name, _ in expected.xattrs}
        actual_names = {name for name, _ in actual.xattrs}
        added = sorted(actual_names - expected_names)
        missing = sorted(expected_names - actual_names)
        if added:
            differences.append(f"added xattrs: {', '.join(added)}")
        if missing:
            differences.append(f"missing xattrs: {', '.join(missing)}")
        if not added and not missing:
            differences.append("xattr contents")
    if expected.acl_and_flags_listing != actual.acl_and_flags_listing:
        differences.append("ACL")
    return ", ".join(differences) or "unknown"


def has_only_added_provenance_xattr(
    expected: MetadataSnapshot,
    actual: MetadataSnapshot,
) -> bool:
    """Accepte seulement l'ajout d'une provenance auparavant absente."""
    for name in ("mode", "uid", "gid", "flags", "atime_ns", "mtime_ns", "birthtime_ns"):
        if getattr(expected, name) != getattr(actual, name):
            return False
    if expected.acl_and_flags_listing != actual.acl_and_flags_listing:
        return False
    if any(name == PROVENANCE_XATTR for name, _ in expected.xattrs):
        return False
    actual_other = tuple(item for item in actual.xattrs if item[0] != PROVENANCE_XATTR)
    if actual_other != expected.xattrs:
        return False
    actual_provenance = tuple(item for item in actual.xattrs if item[0] == PROVENANCE_XATTR)
    return len(actual_provenance) == 1


def assert_metadata_matches(path: Path, expected: MetadataSnapshot) -> None:
    actual = metadata_snapshot(path)
    if actual != expected:
        raise MetadataMismatchError(path, expected, actual)


def assert_metadata_matches_fd(
    file_descriptor: int,
    path: Path,
    expected: MetadataSnapshot,
) -> None:
    actual = metadata_snapshot_fd(file_descriptor, path)
    if actual != expected:
        raise MetadataMismatchError(path, expected, actual)


def is_native_library_name(name: str) -> bool:
    """Détecte les noms usuels de bibliothèques ou d'objets natifs."""
    lowered = name.casefold()
    return (
        lowered.endswith(tuple(NATIVE_LIBRARY_SUFFIXES))
        or ".dylib." in lowered
        or ".so." in lowered
    )


def stable_header(path: Path) -> bytes | None:
    """Lit un en-tête sans lien et refuse toute identité instable."""
    try:
        file_descriptor = nofollow_open(path)
    except OSError:
        return None
    try:
        before = os.fstat(file_descriptor)
        if not stat.S_ISREG(before.st_mode):
            return None
        header = os.read(file_descriptor, EXECUTABLE_HEADER_SIZE)
        after = os.fstat(file_descriptor)
    except OSError:
        return None
    finally:
        os.close(file_descriptor)
    if identity_from_stat(before) != identity_from_stat(after):
        return None
    try:
        if identity_from_stat(lstat_regular(path)) != identity_from_stat(after):
            return None
    except (DedupeError, OSError):
        return None
    return header


def executable_risk_reason(path: Path) -> str | None:
    """Retourne un motif de refus pour l'exception de provenance, sinon rien.

    Cette classification n'autorise jamais une modification. Elle sert
    uniquement à refuser l'exception très étroite sur com.apple.provenance.
    """
    if any(component.casefold().endswith(tuple(CODE_BUNDLE_SUFFIXES)) for component in path.parts):
        return "inside a code bundle"
    if is_native_library_name(path.name):
        return "native library or object name"
    try:
        file_stat = lstat_regular(path)
        if file_stat.st_mode & 0o111:
            return "executable bit"
        xattrs = list_xattrs(path)
    except (DedupeError, OSError):
        return "file type could not be checked"
    if any(name.startswith(CODE_SIGNING_XATTR_PREFIX) for name in xattrs):
        return "code-signing xattr"
    header = stable_header(path)
    if header is None:
        return "file type could not be checked"
    if header.startswith(b"#!"):
        return "shebang"
    if header[:4] in MACHO_MAGICS:
        return "Mach-O header"
    if header.startswith(b"\x7fELF"):
        return "ELF header"
    if header.startswith(b"MZ"):
        return "DOS/PE header"
    if header.startswith(b"!<arch>\n"):
        return "native library archive"
    return None


def executable_risk_reason_fd(file_descriptor: int, display_path: Path) -> str | None:
    """Classe un fichier ouvert et son emplacement logique de façon conservative."""
    try:
        current_path = file_descriptor_path(file_descriptor)
        paths = (display_path, current_path)
        if any(
            component.casefold().endswith(tuple(CODE_BUNDLE_SUFFIXES))
            for path in paths
            for component in path.parts
        ):
            return "inside a code bundle"
        if any(is_native_library_name(path.name) for path in paths):
            return "native library or object name"
        before = identity_from_stat(os.fstat(file_descriptor))
        if before.nlink != 1:
            return "unsafe link count"
        file_stat = os.fstat(file_descriptor)
        if file_stat.st_mode & 0o111:
            return "executable bit"
        if not file_descriptor_matches_path(file_descriptor, current_path):
            return "file type could not be checked"
        xattrs = list_xattrs(current_path)
        if (
            identity_from_stat(os.fstat(file_descriptor)) != before
            or not file_descriptor_matches_path(file_descriptor, current_path)
        ):
            return "file type could not be checked"
        if any(name.startswith(CODE_SIGNING_XATTR_PREFIX) for name in xattrs):
            return "code-signing xattr"
        header = os.pread(file_descriptor, EXECUTABLE_HEADER_SIZE, 0)
        if identity_from_stat(os.fstat(file_descriptor)) != before:
            return "file type could not be checked"
    except (DedupeError, OSError):
        return "file type could not be checked"
    if header.startswith(b"#!"):
        return "shebang"
    if header[:4] in MACHO_MAGICS:
        return "Mach-O header"
    if header.startswith(b"\x7fELF"):
        return "ELF header"
    if header.startswith(b"MZ"):
        return "DOS/PE header"
    if header.startswith(b"!<arch>\n"):
        return "native library archive"
    return None


def provenance_tolerance_reason(*paths: Path) -> str | None:
    """Retourne le premier motif interdisant l'exception de provenance."""
    for path in paths:
        reason = executable_risk_reason(path)
        if reason is not None:
            return reason
    return None


def provenance_tolerance_reason_fd(*files: tuple[int, Path]) -> str | None:
    for file_descriptor, display_path in files:
        reason = executable_risk_reason_fd(file_descriptor, display_path)
        if reason is not None:
            return reason
    return None


def assert_metadata_matches_or_added_provenance(
    path: Path,
    expected: MetadataSnapshot,
    source: FileRecord,
    target: FileRecord,
) -> bool:
    """Valide les métadonnées, avec une unique exception contrôlée.

    Le booléen indique qu'un xattr com.apple.provenance a été toléré. Cette
    exception exige que la source, la cible et le clone réel soient tous des
    fichiers ordinaires non exécutables.
    """
    if not path_matches_identity(source.path, source.identity):
        raise DedupeError(
            f"Source changed before com.apple.provenance could be accepted: {source.path}"
        )
    actual = metadata_snapshot(path)
    if actual == expected:
        return False
    if not has_only_added_provenance_xattr(expected, actual):
        raise MetadataMismatchError(path, expected, actual)
    reason = provenance_tolerance_reason(source.path, target.path, path)
    if reason is not None:
        mismatch = MetadataMismatchError(path, expected, actual)
        raise ProvenancePreflightError(
            f"{mismatch}; com.apple.provenance cannot be accepted ({reason})"
        ) from mismatch
    return True


def assert_metadata_matches_or_added_provenance_fd(
    file_descriptor: int,
    path: Path,
    expected: MetadataSnapshot,
    source_fd: int,
    source: FileRecord,
    target_fd: int,
    target: FileRecord,
) -> bool:
    """Version ancrée sur FD de l'exception stricte de provenance."""
    if (
        identity_from_stat(os.fstat(source_fd)) != source.identity
        or not file_descriptor_matches_path(source_fd, source.path)
    ):
        raise DedupeError(
            f"Source changed before com.apple.provenance could be accepted: {source.path}"
        )
    actual = metadata_snapshot_fd(file_descriptor, path)
    if actual == expected:
        return False
    if not has_only_added_provenance_xattr(expected, actual):
        raise MetadataMismatchError(path, expected, actual)
    reason = provenance_tolerance_reason_fd(
        (source_fd, source.path),
        (target_fd, target.path),
        (file_descriptor, path),
    )
    if reason is not None:
        mismatch = MetadataMismatchError(path, expected, actual)
        raise ProvenancePreflightError(
            f"{mismatch}; com.apple.provenance cannot be accepted ({reason})"
        ) from mismatch
    return True


def clone_id(path: Path) -> int | None:
    """Identifiant APFS du flux de données, commun aux clones complets."""
    try:
        return extended_attribute(
            ATTR_CMNEXT_CLONEID,
            "getattrlist(ATTR_CMNEXT_CLONEID)",
            path=path,
        )
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EINVAL}:
            return None
        raise


def clone_id_fd(file_descriptor: int) -> int | None:
    try:
        return extended_attribute(
            ATTR_CMNEXT_CLONEID,
            "fgetattrlist(ATTR_CMNEXT_CLONEID)",
            file_descriptor=file_descriptor,
        )
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EINVAL}:
            return None
        raise


def already_cloned(source: Path, target: Path) -> bool:
    source_clone_id = clone_id(source)
    target_clone_id = clone_id(target)
    return (
        source_clone_id is not None
        and source_clone_id != 0
        and source_clone_id == target_clone_id
    )


def provenance_preflight_signature(
    source: FileRecord,
    target: FileRecord,
) -> tuple[int, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]] | None:
    """Construit une clé de refus prouvé sans relire le contenu des fichiers.

    Une identité modifiée depuis le scan désactive volontairement le préfiltre :
    la transaction normale produira alors son refus précis plutôt que de classer
    la paire comme une incompatibilité de provenance.
    """
    source_stat = lstat_regular(source.path)
    target_stat = lstat_regular(target.path)
    if (
        identity_from_stat(source_stat) != source.identity
        or identity_from_stat(target_stat) != target.identity
    ):
        return None
    return target_stat.st_dev, xattr_fingerprint(source.path), xattr_fingerprint(target.path)


def has_ambiguous_path_component(path: Path) -> bool:
    return any("\n" in component or "\r" in component for component in path.parts)


def should_skip_file(path: Path, file_stat: os.stat_result, root_device: int) -> str | None:
    if has_ambiguous_path_component(path):
        return "ambiguous_name"
    if file_stat.st_dev != root_device:
        return "other_filesystem"
    if not stat.S_ISREG(file_stat.st_mode):
        return "non_regular_file"
    if file_stat.st_nlink != 1:
        return "existing_hard_link"
    if getattr(file_stat, "st_flags", 0) & SF_DATALESS:
        return "non_local_file"
    try:
        if is_sparse(path, file_stat):
            return "sparse_file"
        if has_compressed_data(path):
            return "compressed_apfs_file"
    except OSError as exc:
        return f"metadata_unavailable:{exc.errno}"
    return None


def is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def find_containing_root(path: Path, roots: list[Path]) -> Path | None:
    """Retourne l'unique racine contenant ``path`` (via ``is_within``), ou ``None``.

    Les racines étant non chevauchantes après ``normalize_roots``, au plus une
    racine correspond.
    """
    return next((root for root in roots if is_within(path, root)), None)


def walk_candidates(
    roots: Sequence[Path],
    state_directory: Path | None,
    minimum_size: int,
    progress: ConsoleProgress | None = None,
) -> tuple[dict[int, list[Path]], Counter[str], list[str], int]:
    root_device = validate_root(roots[0]).st_dev
    # Toutes les racines partagent le même st_dev par construction (normalize_roots) ;
    # on valide chacune défensivement pour obtenir un message clair avant le parcours.
    for root in roots:
        validate_root(root)
    sizes: dict[int, list[Path]] = defaultdict(list)
    skipped: Counter[str] = Counter()
    errors: list[str] = []
    eligible_files = 0
    examined_entries = 0
    if progress is not None:
        if len(roots) == 1:
            progress.phase(f"Scan: walking {roots[0]}")
        else:
            progress.phase(f"Scan: walking {len(roots)} roots")
    pending = list(roots)
    while pending:
        directory = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            errors.append(f"Cannot read {directory}: {exc}")
            continue
        for entry in entries:
            examined_entries += 1
            if progress is not None:
                progress.update(
                    "Scan: walking",
                    examined_entries,
                    detail=f"{eligible_files} eligible files",
                )
            path = Path(entry.path)
            if state_directory is not None and is_within(path, state_directory):
                skipped["state_directory"] += 1
                continue
            if has_ambiguous_path_component(path):
                skipped["ambiguous_name"] += 1
                continue
            try:
                file_stat = entry.stat(follow_symlinks=False)
            except OSError as exc:
                errors.append(f"Cannot inspect {path}: {exc}")
                continue
            if stat.S_ISLNK(file_stat.st_mode):
                skipped["symbolic_link"] += 1
                continue
            if stat.S_ISDIR(file_stat.st_mode):
                if file_stat.st_dev != root_device:
                    skipped["mount_point"] += 1
                else:
                    pending.append(path)
                continue
            reason = should_skip_file(path, file_stat, root_device)
            if reason:
                skipped[reason] += 1
                continue
            if file_stat.st_size < minimum_size:
                skipped["below_minimum_size"] += 1
                continue
            eligible_files += 1
            sizes[file_stat.st_size].append(path)
    return sizes, skipped, errors, eligible_files


def scan(
    roots: Sequence[Path],
    state_directory: Path | None,
    minimum_size: int,
    progress: ConsoleProgress | None = None,
    *,
    workers: int = DEFAULT_SCAN_WORKERS,
) -> ScanResult:
    if not 1 <= workers <= MAX_SCAN_WORKERS:
        raise DedupeError(f"--workers must be between 1 and {MAX_SCAN_WORKERS}")
    roots = [Path(root).absolute() for root in roots]
    sizes, skipped, errors, eligible_files = walk_candidates(
        roots, state_directory, minimum_size, progress
    )
    groups: dict[tuple[int, str], list[FileRecord]] = defaultdict(list)
    files_to_hash = sum(len(paths) for paths in sizes.values() if len(paths) > 1)
    hashed_files = 0
    if progress is not None:
        progress.phase(
            f"Scan: eligible files: {eligible_files}; SHA-256 files to hash: {files_to_hash}; workers: {workers}"
        )
    hash_tasks = (
        (size, path)
        for size, paths in sizes.items()
        if len(paths) > 1
        for path in sorted(paths, key=os.fspath)
    )
    for size, path, digest, identity, error in ordered_parallel_map(
        hash_tasks, digest_scan_file, workers
    ):
        if error is not None:
            skipped["unstable_or_inaccessible"] += 1
            errors.append(error)
        else:
            assert digest is not None
            assert identity is not None
            if identity.size != size:
                skipped["changed_during_scan"] += 1
            else:
                groups[(size, digest)].append(FileRecord(path, identity, digest))
        hashed_files += 1
        if progress is not None:
            progress.update("Scan: SHA-256", hashed_files, files_to_hash)

    candidate_groups = [records for records in groups.values() if len(records) > 1]
    verified_groups = [[records[0]] for records in candidate_groups]
    pairs_to_compare = sum(len(records) - 1 for records in candidate_groups)
    compared_pairs = 0
    if progress is not None:
        progress.phase(
            f"Scan: byte-for-byte pairs to compare: {pairs_to_compare}; workers: {workers}"
        )
    comparison_tasks = (
        (group_index, records[0], target)
        for group_index, records in enumerate(candidate_groups)
        for target in records[1:]
    )
    for group_index, target, equal, error in ordered_parallel_map(
        comparison_tasks, compare_scan_files, workers
    ):
        if error is not None:
            skipped["unstable_or_inaccessible"] += 1
            errors.append(error)
        elif equal:
            verified_groups[group_index].append(target)
        else:
            skipped["hash_collision_or_change"] += 1
        compared_pairs += 1
        if progress is not None:
            progress.update("Scan: full comparison", compared_pairs, pairs_to_compare)
    verified_groups = [records for records in verified_groups if len(records) > 1]
    root_device = roots[0].lstat().st_dev
    result = ScanResult(roots, root_device, verified_groups, skipped, errors, eligible_files)
    if progress is not None:
        duplicate_files = sum(len(group) - 1 for group in result.groups)
        progress.phase(
            f"Scan complete: duplicate groups: {len(result.groups)}; files to deduplicate: {duplicate_files}"
        )
    return result


def run_lsof(*paths: Path) -> set[int]:
    if not paths:
        raise ValueError("At least one path is required for lsof")
    requested_paths = ", ".join(str(path) for path in paths)
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    if not Path(lsof).exists():
        raise DedupeError("lsof is required in apply mode so open files can be skipped safely.")
    result = subprocess.run(
        [lsof, "-Fp", "--", *(str(path) for path in paths)],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=20,
    )
    if result.returncode not in {0, 1}:
        raise DedupeError(f"lsof failed for {requested_paths}: {result.stderr.strip()}")
    pids = {int(line[1:]) for line in result.stdout.splitlines() if line.startswith("p")}
    return pids - {os.getpid()}


def assert_quiescent(*paths: Path) -> None:
    pids = run_lsof(*paths)
    if pids:
        formatted = ", ".join(str(pid) for pid in sorted(pids))
        requested_paths = ", ".join(str(path) for path in paths)
        raise DedupeError(f"File is open by PID(s) {formatted}; skipped safely: {requested_paths}")


def current_record_matches(record: FileRecord) -> bool:
    try:
        digest, identity = stable_digest(record.path)
    except (DedupeError, OSError):
        return False
    return digest == record.digest and identity == record.identity


def native_clone_from_fd(source_fd: int, destination_directory_fd: int, destination_name: str) -> None:
    require_macos()
    assert LIBC is not None
    result = LIBC.fclonefileat(source_fd, destination_directory_fd, os.fsencode(destination_name), 0)
    if result:
        raise_errno("fclonefileat")


def verify_full_clone(source_fd: int, temporary: Path) -> int:
    """Exige la preuve APFS que le clone partage tout son flux de données."""
    source_clone_id = clone_id_fd(source_fd)
    temporary_clone_id = clone_id(temporary)
    if (
        source_clone_id is None
        or source_clone_id == 0
        or source_clone_id != temporary_clone_id
    ):
        raise DedupeError(f"The result is not a verifiable APFS clone: {temporary}")
    source_flags = extended_flags_fd(source_fd)
    temporary_flags = extended_flags(temporary)
    if not (
        source_flags & EF_SHARES_ALL_BLOCKS
        and temporary_flags & EF_SHARES_ALL_BLOCKS
    ):
        raise DedupeError(f"The result does not share all APFS blocks: {temporary}")
    return source_clone_id


def verify_full_clone_fds(source_fd: int, temporary_fd: int, temporary: Path) -> int:
    source_clone_id = clone_id_fd(source_fd)
    temporary_clone_id = clone_id_fd(temporary_fd)
    if (
        source_clone_id is None
        or source_clone_id == 0
        or source_clone_id != temporary_clone_id
    ):
        raise DedupeError(f"The result is not a verifiable APFS clone: {temporary}")
    source_flags = extended_flags_fd(source_fd)
    temporary_flags = extended_flags_fd(temporary_fd)
    if not (
        source_flags & EF_SHARES_ALL_BLOCKS
        and temporary_flags & EF_SHARES_ALL_BLOCKS
    ):
        raise DedupeError(f"The result does not share all APFS blocks: {temporary}")
    return source_clone_id


def copy_target_metadata(target: Path, temporary: Path) -> None:
    require_macos()
    assert LIBC is not None
    result = LIBC.copyfile(os.fsencode(target), os.fsencode(temporary), None, COPYFILE_METADATA)
    if result:
        raise_errno("copyfile(COPYFILE_METADATA)")


def copy_target_metadata_fds(
    target_fd: int,
    target: Path,
    temporary_fd: int,
    temporary: Path,
) -> None:
    if (
        not file_descriptor_matches_path(target_fd, target)
        or not file_descriptor_matches_path(temporary_fd, temporary)
    ):
        raise DedupeError("A path changed before metadata could be copied")
    target_before = identity_from_stat(os.fstat(target_fd))
    copy_target_metadata(target, temporary)
    if (
        identity_from_stat(os.fstat(target_fd)) != target_before
        or not file_descriptor_matches_path(target_fd, target)
        or not file_descriptor_matches_path(temporary_fd, temporary)
    ):
        raise DedupeError("A file changed while metadata was being copied")


def set_birthtime(path: Path, timestamp_ns: int) -> None:
    """Restaure la date de création cible, non restaurée par copyfile()."""
    require_macos()
    assert LIBC is not None
    attributes = AttrList(ATTR_BIT_MAP_COUNT, 0, ATTR_CMN_CRTIME, 0, 0, 0, 0)
    value = Timespec(timestamp_ns // 1_000_000_000, timestamp_ns % 1_000_000_000)
    result = LIBC.setattrlist(
        os.fsencode(path), ctypes.byref(attributes), ctypes.byref(value), ctypes.sizeof(value), 0
    )
    if result:
        raise_errno("setattrlist(ATTR_CMN_CRTIME)")


def set_birthtime_fd(
    file_descriptor: int,
    path: Path,
    timestamp_ns: int,
) -> None:
    if not file_descriptor_matches_path(file_descriptor, path):
        raise DedupeError(f"Path changed before the creation date could be restored: {path}")
    set_birthtime(path, timestamp_ns)
    if not file_descriptor_matches_path(file_descriptor, path):
        raise DedupeError(f"File changed while the creation date was being restored: {path}")


def rename_swap(parent_fd: int, left_name: str, right_name: str) -> None:
    require_macos()
    assert LIBC is not None
    result = LIBC.renameatx_np(
        parent_fd,
        os.fsencode(left_name),
        parent_fd,
        os.fsencode(right_name),
        RENAME_SWAP,
    )
    if result:
        raise_errno("renameatx_np(RENAME_SWAP)")


def fsync_directory(directory_fd: int) -> None:
    try:
        os.fsync(directory_fd)
    except OSError as exc:
        raise DedupeError(f"Cannot sync the transaction folder: {exc}") from exc


def path_matches_identity(path: Path, expected: FileIdentity) -> bool:
    try:
        return identity_from_stat(path.lstat()) == expected
    except OSError:
        return False


def assert_parent_stable(
    parent_fd: int,
    parent: Path,
    initial_path: Path,
) -> None:
    try:
        current_path = file_descriptor_path(parent_fd)
    except DedupeError as exc:
        raise DedupeError(f"Cannot verify parent folder: {parent}") from exc
    if not directory_matches_path(parent_fd, parent) or current_path != initial_path:
        raise DedupeError(f"Parent folder changed or moved: {parent}")


def unlink_at_and_sync(directory_fd: int, name: str) -> None:
    os.unlink(name, dir_fd=directory_fd)
    fsync_directory(directory_fd)


def open_relative_directory(root_fd: int, components: tuple[str, ...]) -> int:
    current_fd = os.dup(root_fd)
    try:
        for component in components:
            if component in {"", ".", ".."}:
                raise DedupeError("Ambiguous recovery path component")
            next_fd = os.open(component, directory_open_flags(), dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except Exception:
        os.close(current_fd)
        raise


def assert_recovery_parent_contained(
    root_fd: int,
    root: Path,
    root_initial_path: Path,
    parent_fd: int,
) -> None:
    if not directory_matches_path(root_fd, root):
        raise DedupeError(f"Recovery root changed or moved: {root}")
    current_root = file_descriptor_path(root_fd)
    current_parent = file_descriptor_path(parent_fd)
    if current_root != root_initial_path or not is_within(current_parent, current_root):
        raise DedupeError("Recovery folder is outside the allowed root")


class Journal:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle = path.open("a", encoding="utf-8")

    def append(self, event: str, **fields: object) -> None:
        payload = {"event": event, "timestamp_ns": time.time_ns(), **fields}
        self._handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        self._handle.flush()
        os.fsync(self._handle.fileno())

    def close(self) -> None:
        self._handle.close()


def validated_state_directory(roots: Sequence[Path], requested: Path | None, create: bool) -> Path:
    state_directory = (requested or roots[0] / DEFAULT_STATE_DIRECTORY).absolute()
    if has_ambiguous_path_component(state_directory):
        raise DedupeError(f"The state folder contains an ambiguous path component: {state_directory}")
    for root in roots:
        if is_within(root, state_directory):
            raise DedupeError(
                f"The state folder cannot be a target or a parent of a target: {state_directory}"
            )
    if create:
        state_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        directory_stat = state_directory.lstat()
    except OSError as exc:
        raise DedupeError(f"Cannot access state folder {state_directory}: {exc}") from exc
    if stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode):
        raise DedupeError(f"The state path must be a real folder: {state_directory}")
    mode = stat.S_IMODE(directory_stat.st_mode)
    if mode & 0o077:
        raise DedupeError(f"The state folder must be private (0700): {state_directory}")
    if directory_stat.st_uid != os.geteuid():
        raise DedupeError(f"The state folder must belong to the current user: {state_directory}")
    return state_directory


def create_state_directory(roots: Sequence[Path], requested: Path | None) -> Path:
    return validated_state_directory(
        [Path(root).absolute() for root in roots], requested, create=True
    )


def serialize_metadata(snapshot: MetadataSnapshot) -> dict[str, object]:
    data = asdict(snapshot)
    # Le journal est JSON. Les tuples deviennent des listes à la relecture ;
    # les normaliser ici rend la comparaison de récupération exacte.
    data["xattrs"] = [list(attribute) for attribute in snapshot.xattrs]
    return data


def deserialize_metadata_snapshot(data: object) -> MetadataSnapshot | None:
    """Relit un instantané de journal sans assouplir son schéma."""
    if not isinstance(data, dict):
        return None
    try:
        xattrs_data = data["xattrs"]
        if not isinstance(xattrs_data, list):
            return None
        xattrs: list[tuple[str, str]] = []
        for item in xattrs_data:
            if not (
                isinstance(item, list)
                and len(item) == 2
                and isinstance(item[0], str)
                and isinstance(item[1], str)
            ):
                return None
            xattrs.append((item[0], item[1]))
        integer_fields = ("mode", "uid", "gid", "flags", "atime_ns", "mtime_ns", "birthtime_ns")
        if any(type(data[name]) is not int for name in integer_fields):
            return None
        acl = data["acl_and_flags_listing"]
        if not isinstance(acl, str):
            return None
        return MetadataSnapshot(
            mode=data["mode"],
            uid=data["uid"],
            gid=data["gid"],
            flags=data["flags"],
            atime_ns=data["atime_ns"],
            mtime_ns=data["mtime_ns"],
            birthtime_ns=data["birthtime_ns"],
            xattrs=tuple(xattrs),
            acl_and_flags_listing=acl,
        )
    except KeyError:
        return None


def replace_with_verified_clone(
    source: FileRecord,
    target: FileRecord,
    journal: Journal,
    after_swap: Callable[[], None] | None = None,
) -> bool:
    """Transaction locale : clone, vérification, échange atomique, vérification."""
    if source.path == target.path:
        return False
    # Le scan vient de vérifier les contenus octet par octet. Si ces chemins
    # appartiennent déjà à une même famille de clones, ne rien modifier est
    # toujours sûr, même si un tiers les a changés depuis le scan. Cette sortie
    # évite deux rehashages complets et deux appels à lsof par paire idempotente.
    if already_cloned(source.path, target.path):
        return False
    if not current_record_matches(source):
        raise DedupeError(f"Source changed since the scan: {source.path}")
    if not current_record_matches(target):
        raise DedupeError(f"Target changed since the scan: {target.path}")
    parent = target.path.parent
    temporary_name = f".tmp{TEMP_MARKER}{uuid.uuid4().hex}.tmp"
    temporary = parent / temporary_name
    parent_fd: int | None = None
    source_fd: int | None = None
    target_fd: int | None = None
    temporary_fd: int | None = None
    swapped = False
    committed = False
    swapped_target_identity: FileIdentity | None = None
    saved_original_identity: FileIdentity | None = None
    try:
        parent_fd = open_directory(parent)
        parent_initial_path = file_descriptor_path(parent_fd)
        if not directory_matches_path(parent_fd, parent):
            raise DedupeError(f"Parent folder changed before replacement: {parent}")
        source_fd = nofollow_open(source.path)
        target_fd = open_regular_at(parent_fd, target.path.name)
        source_before = identity_from_stat(os.fstat(source_fd))
        if source_before != source.identity:
            raise DedupeError(f"Source changed before cloning: {source.path}")
        if (
            identity_from_stat(os.fstat(target_fd)) != target.identity
            or not file_descriptor_matches_path(target_fd, target.path)
        ):
            raise DedupeError(f"Target changed before cloning: {target.path}")
        target_metadata = metadata_snapshot_fd(target_fd, target.path)
        try:
            os.stat(temporary_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise DedupeError(f"Temporary name already exists; skipped safely: {temporary}")
        native_clone_from_fd(source_fd, parent_fd, temporary_name)
        temporary_fd = open_regular_at(parent_fd, temporary_name)
        if identity_from_stat(os.fstat(source_fd)) != source_before:
            raise DedupeError(f"Source changed while cloning: {source.path}")
        source_clone_id = verify_full_clone_fds(source_fd, temporary_fd, temporary)
        copy_target_metadata_fds(target_fd, target.path, temporary_fd, temporary)
        set_birthtime_fd(temporary_fd, temporary, target_metadata.birthtime_ns)
        # Un clone peut recevoir un xattr système supplémentaire. Le constater
        # avant le rehashage évite une lecture complète inutile. La seule
        # exception admise est l'ajout de provenance sur un fichier ordinaire.
        assert_metadata_matches_or_added_provenance_fd(
            temporary_fd,
            temporary,
            target_metadata,
            source_fd,
            source,
            target_fd,
            target,
        )
        assert_parent_stable(parent_fd, parent, parent_initial_path)
        if (
            not file_descriptor_matches_path(source_fd, source.path)
            or not file_descriptor_matches_path(target_fd, target.path)
        ):
            raise DedupeError("Source or target changed before the open-file check")
        # Un seul lsof suffit pour refuser si la source ou la cible est ouverte.
        # Les deux chemins sont passés ensemble pour éviter un second parcours
        # complet de la table des fichiers ouverts.
        assert_quiescent(source.path, target.path)
        assert_parent_stable(parent_fd, parent, parent_initial_path)
        if (
            identity_from_stat(os.fstat(source_fd)) != source_before
            or not file_descriptor_matches_path(source_fd, source.path)
            or not file_descriptor_matches_path(target_fd, target.path)
        ):
            raise DedupeError("Source or target changed after the open-file check")
        temporary_digest, temporary_identity = stable_digest_fd(temporary_fd, temporary)
        if temporary_digest != target.digest or temporary_identity.size != target.identity.size:
            raise DedupeError(f"Temporary clone content could not be verified: {temporary}")
        restore_file_times_fd(temporary_fd, target_metadata, temporary)
        provenance_tolerated = assert_metadata_matches_or_added_provenance_fd(
            temporary_fd,
            temporary,
            target_metadata,
            source_fd,
            source,
            target_fd,
            target,
        )
        target_digest, target_identity = stable_digest_fd(target_fd, target.path)
        if target_digest != target.digest or target_identity != target.identity:
            raise DedupeError(f"Target changed before the atomic swap: {target.path}")
        restore_file_times_fd(target_fd, target_metadata, target.path)
        assert_metadata_matches_fd(target_fd, target.path, target_metadata)
        assert_parent_stable(parent_fd, parent, parent_initial_path)
        if not named_file_matches_descriptor(parent_fd, target.path.name, target_fd):
            raise DedupeError(f"Target moved before the atomic swap: {target.path}")
        assert_quiescent(target.path)
        assert_parent_stable(parent_fd, parent, parent_initial_path)
        if (
            not named_file_matches_descriptor(parent_fd, target.path.name, target_fd)
            or not named_file_matches_descriptor(parent_fd, temporary_name, temporary_fd)
        ):
            raise DedupeError("Target or temporary file changed before preparation")
        journal.append(
            "prepared",
            source=str(source.path),
            target=str(target.path),
            temporary=str(temporary),
            digest=target.digest,
            metadata=serialize_metadata(target_metadata),
            provenance_tolerated=provenance_tolerated,
        )
        assert_parent_stable(parent_fd, parent, parent_initial_path)
        if (
            not named_file_matches_descriptor(parent_fd, target.path.name, target_fd)
            or not named_file_matches_descriptor(parent_fd, temporary_name, temporary_fd)
        ):
            raise DedupeError("Target or temporary file changed before the atomic swap")
        rename_swap(parent_fd, temporary_name, target.path.name)
        swapped = True
        fsync_directory(parent_fd)
        if (
            not named_file_matches_descriptor(parent_fd, target.path.name, temporary_fd)
            or not named_file_matches_descriptor(parent_fd, temporary_name, target_fd)
        ):
            raise DedupeError("The atomic swap could not be matched to the open files")
        saved_original_identity = identity_from_stat(os.fstat(target_fd))
        target_digest, target_identity = stable_digest_fd(temporary_fd, target.path)
        if target_digest != target.digest or target_identity.inode == target.identity.inode:
            raise DedupeError(f"Immediate check after the atomic swap failed: {target.path}")
        restore_file_times_fd(temporary_fd, target_metadata, target.path)
        swapped_target_identity = identity_from_stat(os.fstat(temporary_fd))
        target_provenance_tolerated = assert_metadata_matches_or_added_provenance_fd(
            temporary_fd,
            target.path,
            target_metadata,
            source_fd,
            source,
            target_fd,
            target,
        )
        if target_provenance_tolerated and not provenance_tolerated:
            raise DedupeError(
                "com.apple.provenance was added after preparation; restore is required."
            )
        if clone_id_fd(temporary_fd) != source_clone_id:
            raise DedupeError(f"Target is not a verifiable APFS clone after the swap: {target.path}")
        swapped_target_identity = identity_from_stat(os.fstat(temporary_fd))
        journal.append("swapped", source=str(source.path), target=str(target.path), temporary=str(temporary))
        if after_swap is not None:
            after_swap()
        if (
            identity_from_stat(os.fstat(temporary_fd)) != swapped_target_identity
            or not named_file_matches_descriptor(parent_fd, target.path.name, temporary_fd)
        ):
            raise DedupeError(f"Final check after the atomic swap failed: {target.path}")
        target_digest, target_identity = stable_digest_fd(temporary_fd, target.path)
        if target_digest != target.digest or target_identity != swapped_target_identity:
            raise DedupeError(f"Final check after the atomic swap failed: {target.path}")
        restore_file_times_fd(temporary_fd, target_metadata, target.path)
        swapped_target_identity = identity_from_stat(os.fstat(temporary_fd))
        target_provenance_tolerated = assert_metadata_matches_or_added_provenance_fd(
            temporary_fd,
            target.path,
            target_metadata,
            source_fd,
            source,
            target_fd,
            target,
        )
        if target_provenance_tolerated and not provenance_tolerated:
            raise DedupeError(
                "com.apple.provenance was added after preparation; restore is required."
            )
        swapped_target_identity = identity_from_stat(os.fstat(temporary_fd))
        if not named_file_matches_descriptor(parent_fd, temporary_name, target_fd):
            raise DedupeError(f"Saved original changed or moved: {temporary}")
        backup_digest, _ = stable_digest_fd(target_fd, temporary)
        if backup_digest != target.digest:
            raise DedupeError(f"Saved original no longer matches the initial target: {temporary}")
        restore_file_times_fd(target_fd, target_metadata, temporary)
        assert_metadata_matches_fd(target_fd, temporary, target_metadata)
        if not named_file_matches_descriptor(parent_fd, temporary_name, target_fd):
            raise DedupeError(f"Saved original changed before cleanup: {temporary}")
        committed = True
        unlink_at_and_sync(parent_fd, temporary_name)
        journal.append("completed", source=str(source.path), target=str(target.path), temporary=str(temporary))
    except Exception as original_error:
        if swapped and not committed and temporary_fd is not None and target_fd is not None:
            target_changed = (
                swapped_target_identity is None
                or identity_from_stat(os.fstat(temporary_fd)) != swapped_target_identity
                or not named_file_matches_descriptor(parent_fd, target.path.name, temporary_fd)
            )
            saved_original_changed = (
                saved_original_identity is None
                or identity_from_stat(os.fstat(target_fd)) != saved_original_identity
                or not named_file_matches_descriptor(parent_fd, temporary_name, target_fd)
            )
            if target_changed or saved_original_changed:
                journal.append(
                    "rollback_refused_target_changed",
                    source=str(source.path),
                    target=str(target.path),
                    temporary=str(temporary),
                    error=str(original_error),
                )
                if not saved_original_changed and swapped_target_identity is not None:
                    raise UnsafeTransactionError(
                        "REVIEW NEEDED: the target changed during the final safety check.\n"
                        f"{PROGRAM}: Data status: the current target was left as-is. "
                        "apfs-dedupe did not delete either file. The original file is preserved at:\n"
                        f"{PROGRAM}:   {temporary}\n"
                        f"{PROGRAM}: Next step: keep both files and compare them before deleting either one."
                    ) from original_error
                raise UnsafeTransactionError(
                    "ACTION REQUIRED: a file changed after replacement, and its final state "
                    "could not be confirmed.\n"
                    f"{PROGRAM}: Data status: automatic restore and cleanup stopped immediately "
                    "to avoid further changes.\n"
                    f"{PROGRAM}: Temporary file path: {temporary}\n"
                    f"{PROGRAM}: Next step: stop apps using this folder, then inspect the target "
                    "and temporary file before running apfs-dedupe again."
                ) from original_error
            try:
                rename_swap(parent_fd, temporary_name, target.path.name)
                fsync_directory(parent_fd)
                journal.append("rolled_back", source=str(source.path), target=str(target.path), temporary=str(temporary))
                if not named_file_matches_descriptor(parent_fd, temporary_name, temporary_fd):
                    raise DedupeError("Temporary clone changed after automatic restore")
                unlink_at_and_sync(parent_fd, temporary_name)
            except Exception as rollback_error:
                journal.append(
                    "rollback_failed",
                    source=str(source.path),
                    target=str(target.path),
                    temporary=str(temporary),
                    error=str(rollback_error),
                )
                raise UnsafeTransactionError(
                    "ACTION REQUIRED: automatic restore could not be completed.\n"
                    f"{PROGRAM}: Data status: this replacement could not be confirmed. "
                    "Processing stopped immediately to avoid further changes.\n"
                    f"{PROGRAM}: Temporary file path: {temporary}\n"
                    f"{PROGRAM}: Next step: stop apps using this folder, then inspect the target "
                    "and temporary file before running apfs-dedupe again."
                ) from rollback_error
        elif not swapped and temporary_fd is not None:
            if not named_file_matches_descriptor(parent_fd, temporary_name, temporary_fd):
                journal.append(
                    "cleanup_refused_temporary_changed",
                    source=str(source.path),
                    target=str(target.path),
                    temporary=str(temporary),
                    error=str(original_error),
                )
                raise UnsafeTransactionError(
                    "SAFETY STOP: a temporary clone changed before replacement.\n"
                    f"{PROGRAM}: Data status: the target was not replaced, and apfs-dedupe did not "
                    "delete it. The temporary file may have changed, moved, or been removed.\n"
                    f"{PROGRAM}: Expected temporary-file path: {temporary}\n"
                    f"{PROGRAM}: Next step: keep the target and inspect that path if it exists before "
                    "running apfs-dedupe again."
                ) from original_error
            unlink_at_and_sync(parent_fd, temporary_name)
        raise
    finally:
        for file_descriptor in (temporary_fd, target_fd, source_fd, parent_fd):
            if file_descriptor is not None:
                os.close(file_descriptor)
    return True


def report(scan_result: ScanResult) -> dict[str, object]:
    return {
        "roots": [str(root) for root in scan_result.roots],
        "eligible_files": scan_result.eligible_files,
        "duplicate_groups": len(scan_result.groups),
        "duplicate_files": sum(len(group) - 1 for group in scan_result.groups),
        "logical_bytes_candidate_for_deduplication": scan_result.logical_savings,
        "skipped": dict(sorted(scan_result.skipped.items())),
        "errors": scan_result.errors,
        "groups": [[str(record.path) for record in group] for group in scan_result.groups],
    }


def replacement_error_category(error: DedupeError) -> str:
    """Retourne une catégorie brève qui ne contient jamais un chemin."""
    if isinstance(error, ProvenancePreflightError):
        return "com.apple.provenance not supported"
    if isinstance(error, MetadataMismatchError) or str(error).startswith(
        "Target metadata could not be preserved"
    ):
        return "target metadata could not be preserved"
    message = str(error)
    if message.startswith("File is open"):
        return "file is open"
    if "changed" in message.lower():
        return "file changed during the operation"
    return "safety check did not pass"


def format_apply_skip_reasons(skipped_replacements: Counter[str]) -> str:
    """Conserve une ligne terminale bornée même après beaucoup de refus."""
    if not skipped_replacements:
        return ""
    ordered = sorted(skipped_replacements.items(), key=lambda item: (-item[1], item[0]))
    shown = ordered[:MAX_APPLY_SKIP_REASON_CATEGORIES]
    detail = ", ".join(f"{count} {reason}" for reason, count in shown)
    hidden_categories = len(ordered) - len(shown)
    if hidden_categories:
        detail += f", {hidden_categories} other reason(s)"
    return f"; {detail}"


def apply_report(
    scan_result: ScanResult,
    *,
    completed: int,
    already_cloned_count: int,
    skipped_replacements: Counter[str],
    interrupted: bool,
    journal_path: Path | None,
    state_retained: bool,
) -> dict[str, object]:
    """Rapport compact d'application, sans groupes ni chemins de refus."""
    return {
        "roots": [str(root) for root in scan_result.roots],
        "eligible_files": scan_result.eligible_files,
        "duplicate_groups": len(scan_result.groups),
        "duplicate_files": sum(len(group) - 1 for group in scan_result.groups),
        "logical_bytes_candidate_for_deduplication": scan_result.logical_savings,
        "skipped": dict(sorted(scan_result.skipped.items())),
        "applied": completed,
        "already_cloned": already_cloned_count,
        "skipped_replacements_count": sum(skipped_replacements.values()),
        "skipped_replacement_reasons": dict(sorted(skipped_replacements.items())),
        "interrupted": interrupted,
        "journal": None if journal_path is None else str(journal_path),
        "state_retained": state_retained,
    }


def journal_completed_without_pending_transactions(journal_path: Path) -> bool:
    """Indique si un journal terminé ne contient plus aucune opération à récupérer."""
    pending: set[str] = set()
    run_finished = False
    try:
        for line in journal_path.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            if not isinstance(entry, dict):
                return False
            event = entry.get("event")
            if event in {"prepared", "swapped"}:
                temporary = entry.get("temporary")
                if not isinstance(temporary, str):
                    return False
                pending.add(temporary)
            elif event in {"completed", "rolled_back"}:
                temporary = entry.get("temporary")
                if not isinstance(temporary, str):
                    return False
                pending.discard(temporary)
            elif event in {"run_completed", "run_interrupted"}:
                run_finished = True
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    return run_finished and not pending


def cleanup_completed_default_state(state_directory: Path, requested: Path | None) -> bool:
    """Supprime seulement le journal par défaut prouvé inutile après succès."""
    if requested is not None or not state_directory.is_dir():
        return False
    entries = sorted(state_directory.iterdir(), key=os.fspath)
    journals = [entry for entry in entries if entry.name.startswith("run-") and entry.suffix == ".jsonl"]
    if len(entries) != len(journals) or not all(journal_completed_without_pending_transactions(path) for path in journals):
        return False
    try:
        for journal_path in journals:
            unlink_and_sync(journal_path)
        parent_fd = os.open(state_directory.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            state_directory.rmdir()
            fsync_directory(parent_fd)
        finally:
            os.close(parent_fd)
    except (DedupeError, OSError):
        return False
    return True


def run_apply(
    roots: Sequence[Path],
    state_directory_option: Path | None,
    minimum_size: int,
    progress: ConsoleProgress | None = None,
    *,
    workers: int = DEFAULT_SCAN_WORKERS,
) -> int:
    roots = [Path(root).absolute() for root in roots]
    for root in roots:
        validate_root(root)
    prospective_state_directory = (state_directory_option or roots[0] / DEFAULT_STATE_DIRECTORY).absolute()
    result = scan(roots, prospective_state_directory, minimum_size, progress, workers=workers)
    if result.errors:
        raise DedupeError("The scan reported errors. Apply mode was not started. Fix them and run again.")
    state_directory = create_state_directory(roots, state_directory_option)
    run_id = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex}.jsonl"
    journal = Journal(state_directory / run_id)
    targets_to_process = sum(len(group) - 1 for group in result.groups)
    completed = 0
    already_cloned_count = 0
    processed = 0
    skipped_replacements: Counter[str] = Counter()
    known_provenance_failures: set[
        tuple[int, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]
    ] = set()
    interrupted = False
    if progress is not None:
        progress.phase(f"Apply: replacements to check: {targets_to_process}")
    previous_sigint_handler = signal.getsignal(signal.SIGINT)

    def request_interruption(_signum: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = True

    signal.signal(signal.SIGINT, request_interruption)
    try:
        journal.append("run_started", roots=[str(root) for root in result.roots], version=VERSION)
        for group in result.groups:
            if interrupted:
                break
            source = group[0]
            for target in group[1:]:
                if interrupted:
                    break
                try:
                    if already_cloned(source.path, target.path):
                        already_cloned_count += 1
                    else:
                        provenance_signature = None
                        if known_provenance_failures:
                            provenance_signature = provenance_preflight_signature(source, target)
                        if (
                            provenance_signature is not None
                            and provenance_signature in known_provenance_failures
                            and provenance_tolerance_reason(source.path, target.path) is not None
                        ):
                            skipped_replacements["com.apple.provenance not supported"] += 1
                        elif replace_with_verified_clone(source, target, journal):
                            completed += 1
                        else:
                            already_cloned_count += 1
                except UnsafeTransactionError:
                    # État incohérent (temporaire conservé, rollback échoué) :
                    # arrêt immédiat, on ne continue pas au risque de perdre des données.
                    raise
                except ProvenancePreflightError as replacement_error:
                    # Le premier refus est prouvé après la création d'un clone
                    # temporaire, avant toute bascule. Un hit ultérieur de la
                    # même signature ne fait qu'ignorer la cible : jamais
                    # l'inverse, donc aucune décision dangereuse n'est apprise.
                    if provenance_tolerance_reason(source.path, target.path) is not None:
                        try:
                            provenance_signature = provenance_preflight_signature(source, target)
                        except (DedupeError, OSError):
                            provenance_signature = None
                        if provenance_signature is not None:
                            known_provenance_failures.add(provenance_signature)
                    skipped_replacements[replacement_error_category(replacement_error)] += 1
                except DedupeError as replacement_error:
                    # Transaction annulée proprement (cible intacte ou restaurée) :
                    # on signale et on continue.
                    skipped_replacements[replacement_error_category(replacement_error)] += 1
                processed += 1
                if progress is not None:
                    progress.update(
                        "Apply",
                        processed,
                        targets_to_process,
                        detail=(
                            f"cloned: {completed}; already shared: {already_cloned_count}; "
                            f"skipped safely: {sum(skipped_replacements.values())}"
                        ),
                    )
        if interrupted:
            journal.append(
                "run_interrupted",
                completed=completed,
                processed=processed,
                already_cloned=already_cloned_count,
                skipped_replacements=sum(skipped_replacements.values()),
                skipped_replacement_reasons=dict(sorted(skipped_replacements.items())),
            )
        else:
            journal.append(
                "run_completed",
                completed=completed,
                processed=processed,
                already_cloned=already_cloned_count,
                skipped_replacements=sum(skipped_replacements.values()),
                skipped_replacement_reasons=dict(sorted(skipped_replacements.items())),
            )
    except Exception:
        if progress is not None:
            progress.phase(
                f"Apply stopped early: {processed}/{targets_to_process} replacements checked"
            )
        raise
    finally:
        journal.close()
        signal.signal(signal.SIGINT, previous_sigint_handler)
    state_cleaned = cleanup_completed_default_state(state_directory, state_directory_option)
    summary = apply_report(
        result,
        completed=completed,
        already_cloned_count=already_cloned_count,
        skipped_replacements=skipped_replacements,
        interrupted=interrupted,
        journal_path=None if state_cleaned else journal.path,
        state_retained=not state_cleaned,
    )
    skipped_count = sum(skipped_replacements.values())
    skipped_detail = format_apply_skip_reasons(skipped_replacements)
    if progress is not None:
        if interrupted:
            progress.phase(
                f"STOPPED CLEANLY: Ctrl-C was requested after {processed}/{targets_to_process} "
                f"replacements; {completed} cloned, {skipped_count} skipped safely{skipped_detail}. "
                "The active replacement finished safely. Run the same command again to continue."
            )
        else:
            progress.phase(
                f"Apply complete: cloned: {completed}; already shared: {already_cloned_count}; "
                f"skipped safely: {skipped_count}{skipped_detail}"
            )
    else:
        print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return 130 if interrupted else 0


def valid_recovery_paths(roots: Sequence[Path], temporary: Path, target: Path) -> bool:
    return (
        any(is_within(temporary, root) for root in roots)
        and any(is_within(target, root) for root in roots)
        and temporary.parent == target.parent
        and temporary.name.startswith(".")
        and TEMP_MARKER in temporary.name
        and temporary.name.endswith(".tmp")
    )


def unlink_and_sync(path: Path) -> None:
    parent_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        path.unlink()
        fsync_directory(parent_fd)
    finally:
        os.close(parent_fd)


def run_recover(roots: Sequence[Path], state_directory_option: Path | None) -> int:
    roots = [Path(root).absolute() for root in roots]
    root_handles: list[tuple[Path, int, Path]] = []
    recovered: list[str] = []
    refused: list[str] = []
    try:
        for root in roots:
            root_stat = validate_root(root)
            fd = open_directory(root)
            if (root_stat.st_dev, root_stat.st_ino) != (
                os.fstat(fd).st_dev,
                os.fstat(fd).st_ino,
            ):
                os.close(fd)
                raise DedupeError(f"Recovery root changed before recovery started: {root}")
            initial_path = file_descriptor_path(fd)
            root_handles.append((root, fd, initial_path))
        root_fds = {root: fd for root, fd, _ in root_handles}
        root_initials = {root: initial for root, _, initial in root_handles}
        state_directory = validated_state_directory(roots, state_directory_option, create=False)
        for journal_path in sorted(state_directory.glob("run-*.jsonl")):
            pending: dict[str, dict[str, object]] = {}
            try:
                lines = journal_path.read_text(encoding="utf-8").splitlines()
                for line in lines:
                    entry = json.loads(line)
                    if not isinstance(entry, dict):
                        raise ValueError("journal entry is not an object")
                    temporary = entry.get("temporary")
                    if not temporary:
                        continue
                    if entry.get("event") in {"prepared", "swapped"}:
                        pending[str(temporary)] = {**pending.get(str(temporary), {}), **entry}
                    elif entry.get("event") in {"completed", "rolled_back"}:
                        pending.pop(str(temporary), None)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                refused.append(
                    f"{journal_path}: journal could not be read ({exc}). Automatic cleanup was "
                    "skipped; temporary files were kept."
                )
                continue
            for temporary_string, entry in pending.items():
                temporary = Path(temporary_string)
                target = Path(str(entry["target"]))
                digest = str(entry["digest"]) if "digest" in entry else None
                expected_metadata = entry.get("metadata")
                if not valid_recovery_paths(roots, temporary, target):
                    refused.append(
                        f"{temporary}: recovery path is not safe. Automatic cleanup was skipped; "
                        "the temporary file was kept."
                    )
                    continue
                if not isinstance(expected_metadata, dict):
                    refused.append(
                        f"{temporary}: journal metadata is missing. Automatic cleanup was skipped; "
                        "the temporary file was kept."
                    )
                    continue
                expected_snapshot = deserialize_metadata_snapshot(expected_metadata)
                if expected_snapshot is None:
                    refused.append(
                        f"{temporary}: journal metadata is invalid. Automatic cleanup was skipped; "
                        "the temporary file was kept."
                    )
                    continue
                containing = find_containing_root(temporary, roots)
                if containing is None:
                    refused.append(
                        f"{temporary}: recovery path is outside the allowed root. Automatic cleanup "
                        "was skipped; the temporary file was kept."
                    )
                    continue
                relative_parent = temporary.relative_to(containing).parts[:-1]
                parent_fd: int | None = None
                temporary_fd: int | None = None
                target_fd: int | None = None
                try:
                    parent_fd = open_relative_directory(root_fds[containing], relative_parent)
                    assert_recovery_parent_contained(
                        root_fds[containing],
                        containing,
                        root_initials[containing],
                        parent_fd,
                    )
                    try:
                        temporary_fd = open_regular_at(parent_fd, temporary.name)
                    except FileNotFoundError:
                        continue
                    target_fd = open_regular_at(parent_fd, target.name)
                    temp_digest, temp_identity = stable_digest_fd(temporary_fd, temporary)
                    target_digest, target_identity = stable_digest_fd(target_fd, target)
                    temp_metadata = metadata_snapshot_fd(temporary_fd, temporary)
                    target_metadata = metadata_snapshot_fd(target_fd, target)
                    target_metadata_matches = target_metadata == expected_snapshot
                    if (
                        not target_metadata_matches
                        and entry.get("provenance_tolerated") is True
                        and has_only_added_provenance_xattr(expected_snapshot, target_metadata)
                        and provenance_tolerance_reason_fd((target_fd, target)) is None
                    ):
                        target_metadata_matches = True
                    verified = (
                        digest is not None
                        and temp_digest == digest
                        and target_digest == digest
                        and temp_metadata == expected_snapshot
                        and target_metadata_matches
                        and identity_from_stat(os.fstat(temporary_fd)) == temp_identity
                        and identity_from_stat(os.fstat(target_fd)) == target_identity
                        and named_file_matches_descriptor(parent_fd, temporary.name, temporary_fd)
                        and named_file_matches_descriptor(parent_fd, target.name, target_fd)
                    )
                    assert_recovery_parent_contained(
                        root_fds[containing],
                        containing,
                        root_initials[containing],
                        parent_fd,
                    )
                    if verified:
                        unlink_at_and_sync(parent_fd, temporary.name)
                        recovered.append(str(temporary))
                    else:
                        refused.append(
                            f"{temporary}: content or metadata could not be verified. Automatic cleanup "
                            "was skipped; the temporary file was kept for review."
                        )
                except (OSError, DedupeError) as exc:
                    refused.append(
                        f"{temporary}: recovery could not be confirmed ({exc}). Check whether the "
                        "temporary-file path still exists before taking any action."
                    )
                finally:
                    for file_descriptor in (target_fd, temporary_fd, parent_fd):
                        if file_descriptor is not None:
                            os.close(file_descriptor)
    finally:
        for _, fd, _ in root_handles:
            os.close(fd)
    state_cleaned = cleanup_completed_default_state(state_directory, state_directory_option)
    print(
        json.dumps(
            {
                "removed_temporary_files": recovered,
                "manual_action_required": refused,
                "state_cleaned": state_cleaned,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 1 if refused else 0


def positive_minimum_size(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("--min-size must be at least 1")
    return parsed


def positive_workers(value: str) -> int:
    parsed = int(value)
    if not 1 <= parsed <= MAX_SCAN_WORKERS:
        raise argparse.ArgumentTypeError(
            f"--workers must be between 1 and {MAX_SCAN_WORKERS}"
        )
    return parsed


def normalize_command_arguments(argv: list[str] | None) -> list[str]:
    """Fait du répertoire nu un raccourci vers l'application de clones."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    commands = {"audit", "apply", "recover", "-h", "--help", "--version"}
    if arguments and arguments[0] not in commands:
        return ["apply", *arguments]
    return arguments


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Safely replace identical files with verified APFS clones. "
            "Hard links are never created."
        ),
        epilog="Without a subcommand, target folders are deduplicated directly.",
    )
    parser.add_argument("--version", action="version", version=f"{PROGRAM} {VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("audit", "apply", "recover"):
        command = subparsers.add_parser(name)
        command.add_argument(
            "targets",
            type=Path,
            nargs="+",
            help="one or more APFS folders on the same volume",
        )
        command.add_argument("--state-dir", type=Path, help="private journal folder")
        if name in {"audit", "apply"}:
            command.add_argument(
                "--min-size",
                type=positive_minimum_size,
                default=4096,
                help="minimum file size in bytes",
            )
            command.add_argument(
                "--workers",
                type=positive_workers,
                default=DEFAULT_SCAN_WORKERS,
                help=(
                    "parallel reads for testing only; benchmarks show that one worker is faster "
                    "on APFS disks"
                ),
            )
    apply = subparsers.choices["apply"]
    # Compatibilité avec les commandes antérieures : cette option n'a plus d'effet.
    apply.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    progress = ConsoleProgress()
    try:
        require_macos()
        args = build_parser().parse_args(normalize_command_arguments(argv))
        roots, dropped = normalize_roots(args.targets)
        if dropped:
            print(
                f"{PROGRAM}: Skipped nested target folder(s): "
                f"{', '.join(str(path) for path in dropped)}",
                file=sys.stderr,
            )
        if args.command == "audit":
            state_directory = (
                args.state_dir.absolute() if args.state_dir else roots[0] / DEFAULT_STATE_DIRECTORY
            )
            result = scan(roots, state_directory, args.min_size, progress, workers=args.workers)
            print(json.dumps(report(result), ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        if args.command == "apply":
            return run_apply(roots, args.state_dir, args.min_size, progress, workers=args.workers)
        if args.command == "recover":
            return run_recover(roots, args.state_dir)
        raise AssertionError("Unknown subcommand")
    except KeyboardInterrupt:
        progress.finish()
        print(
            f"{PROGRAM}: INTERRUPTED: Ctrl-C stopped the command immediately.\n"
            f"{PROGRAM}: Data status: temporary files may remain if apply or recover had started.\n"
            f"{PROGRAM}: Next step: keep any .tmp.apfs-dedupe-* files and run recover with the "
            "same roots.",
            file=sys.stderr,
        )
        return 130
    except UnsafeTransactionError as exc:
        progress.finish()
        print(f"{PROGRAM}: {exc}", file=sys.stderr)
        return 2
    except (DedupeError, OSError, subprocess.TimeoutExpired) as exc:
        progress.finish()
        print(f"{PROGRAM}: ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        progress.finish()


if __name__ == "__main__":
    raise SystemExit(main())
