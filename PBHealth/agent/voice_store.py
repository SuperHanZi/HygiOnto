"""Private, immutable M4A originals by exact voice report revision. No playback route."""
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import threading

import checkins
from probes import check_home

LIMIT = 24 * 1024 * 1024
_PUBLISH = threading.Lock()


class Revoked(Exception):
    pass


def _boxes(stream, start, end):
    """Read bounded ISO media box headers, including Apple's 64-bit mdat lengths."""
    for _ in range(1024):
        if start == end:
            return
        if end - start < 8:
            raise checkins.Invalid()
        stream.seek(start)
        size = int.from_bytes(stream.read(4), "big")
        name = stream.read(4)
        header = 8
        if size == 1:
            header = 16
            size = int.from_bytes(stream.read(8), "big")
        if size < header or start + size > end:
            raise checkins.Invalid()
        yield name, start + header, start + size
        start += size
    raise checkins.Invalid()


def _one(stream, bounds, name):
    entries = [(a, b) for tag, a, b in _boxes(stream, *bounds) if tag == name]
    if len(entries) != 1:
        raise checkins.Invalid()
    return entries[0]


def _container(stream, size):
    """Check the advertised single AAC track and framing. Never decode user media."""
    root = (0, size)
    first, end = _one(stream, root, b"ftyp")
    stream.seek(first)
    if first != 8 or end - first < 8 or stream.read(4) not in (b"M4A ", b"mp42", b"isom"):
        raise checkins.Invalid()
    a, b = _one(stream, root, b"mdat")
    if b <= a:
        raise checkins.Invalid()
    bounds = root
    for tag in (b"moov", b"trak", b"mdia"):
        bounds = _one(stream, bounds, tag)
    a, b = _one(stream, bounds, b"hdlr")
    stream.seek(a + 8)
    if b - a < 12 or stream.read(4) != b"soun":
        raise checkins.Invalid()
    for tag in (b"minf", b"stbl", b"stsd"):
        bounds = _one(stream, bounds, tag)
    a, b = bounds
    stream.seek(a + 4)
    if stream.read(4) != b"\x00\x00\x00\x01":
        raise checkins.Invalid()
    a, b = _one(stream, (a + 8, b), b"mp4a")
    a, b = _one(stream, (a + 28, b), b"esds")
    stream.seek(a)
    if not re.search(rb"\x04[\x80-\xff]{0,3}[\x00-\x7f]\x40[\x14-\x17]", stream.read(min(128, b-a))):
        raise checkins.Invalid()


def _path(home, key, revision):
    check_home(home)
    key, revision = checkins.reference(dict(id=key, revision=revision))
    return home / "checkin-audio" / f"{key}.{revision}.m4a"


def _present(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= LIMIT):
        raise ValueError("Unsafe audio file")
    return True


def statuses(home, day):
    result = {}
    for key, revision in checkins.voice_versions(home, day):
        try:
            path = _path(Path(home), key, revision)
            present = False
            if path.parent.exists() or path.parent.is_symlink():
                check_home(path.parent)
                present = _present(path)
        except (OSError, ValueError):
            present = None
        result.setdefault(key, []).append((revision, present))
    return result


def store(home, key, revision, stream, size, granted):
    path = _path(Path(home), key, revision)
    if not 0 < size <= LIMIT:
        raise checkins.Invalid()
    if not checkins.is_voice(home, key, revision):
        raise checkins.Conflict()
    folder = path.parent
    folder.mkdir(mode=0o700, exist_ok=True)
    check_home(folder)
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".incoming-", delete=False) as tmp:
        staging = Path(tmp.name)
        try:
            digest = hashlib.sha256()
            remaining = size
            while remaining:
                chunk = stream.read(min(remaining, 65536))
                if not chunk:
                    raise checkins.Invalid()
                tmp.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            tmp.flush()
            _container(tmp, size)
            os.fsync(tmp.fileno())
            # No service-wide or receipt lock during upload. Publish only complete files.
            with _PUBLISH:
                check_home(folder)
                if not granted():
                    raise Revoked()
                if _present(path):
                    with path.open("rb") as prior:
                        if hashlib.file_digest(prior, "sha256").digest() != digest.digest():
                            raise checkins.Conflict()
                else:
                    os.link(staging, path)
                    staging.unlink()
                    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
        finally:
            staging.unlink(missing_ok=True)
    return dict(status="stored", id=key, revision=revision)
