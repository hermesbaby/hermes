"""Bounded archive extraction into a caller-owned, private directory.

The destination and its parents must not be concurrently modified. Extraction is
not transactional: callers should discard the destination on failure. Archive
parsing and extraction run in a resource-limited subprocess because archive
libraries may allocate large buffers while parsing or decompressing headers.
"""

import errno
import json
import lzma
import os
import pathlib
import stat
import subprocess
import sys
import tarfile
import zipfile

import py7zr
from fastapi import HTTPException
from py7zr.helpers import calculate_crc32
from py7zr.exceptions import CrcError


_CHUNK = 64 * 1024
_MAX_7Z_DICTIONARY = 64 * 1024 * 1024
_MAX_WORKER_MEMORY = 512 * 1024 * 1024
_MAX_WORKER_RESULT = 1024 * 1024
_MAX_WORKER_CPU = 30
_MAX_WORKER_SECONDS = 60


def _bad(detail: str) -> None:
    raise HTTPException(status_code=400, detail=detail)


def _quota() -> None:
    raise HTTPException(status_code=413, detail="Archive extraction quota exceeded")


def _parts(name: str) -> tuple[str, ...]:
    if not isinstance(name, str) or not name or "\x00" in name or "\\" in name:
        _bad("Unsafe archive path")
    if name.startswith("/") or ":" in name:
        _bad("Unsafe archive path")
    parts = tuple(part for part in name.split("/") if part not in ("", "."))
    if ".." in parts:
        _bad("Unsafe archive path")
    return parts


class _Destination:
    def __init__(self, path: pathlib.Path, max_bytes: int, max_entries: int, archive_type: str = ""):
        path.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.archive_type = archive_type
        self.total = 0
        self.names: dict[tuple[str, ...], bool] = {}
        self.count = 0

    def add(self, name: str, directory: bool, size: int) -> tuple[str, ...]:
        self.count += 1
        if self.count > self.max_entries:
            _quota()
        try:
            parts = _parts(name)
        except HTTPException as exc:
            raise HTTPException(status_code=400, detail=f"Unsafe path in {self.archive_type} archive: {name}") from exc
        if not parts and not directory:
            _bad("Invalid archive path")
        if not isinstance(size, int) or size < 0:
            _bad("Invalid archive entry size")
        if size > self.max_bytes - self.total:
            _quota()
        if parts in self.names:
            _bad("Duplicate archive path")
        if any(self.names.get(parts[:i]) is False for i in range(1, len(parts))):
            _bad("File used as a directory")
        if not directory and any(p[:len(parts)] == parts for p in self.names):
            _bad("File used as a directory")
        self.names[parts] = directory
        return parts

    def directory(self, parts: tuple[str, ...]) -> int:
        fd = os.dup(self.fd)
        try:
            for part in parts:
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            return fd
        except BaseException:
            os.close(fd)
            raise

    def mkdir(self, parts: tuple[str, ...]) -> None:
        os.close(self.directory(parts))

    def file(self, parts: tuple[str, ...]):
        parent = self.directory(parts[:-1])
        try:
            fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=parent)
        finally:
            os.close(parent)
        return os.fdopen(fd, "wb")

    def write(self, output, data: bytes) -> int:
        if len(data) > self.max_bytes - self.total:
            _quota()
        written = output.write(data)
        self.total += written
        if written != len(data):
            raise OSError("Short write")
        return written

    def copy(self, source, parts: tuple[str, ...]) -> None:
        with self.file(parts) as output:
            while True:
                data = source.read(min(_CHUNK, self.max_bytes - self.total + 1))
                if not data:
                    break
                self.write(output, data)


class _SevenTarget:
    """Adapter for py7zr 0.21's worker; all writes go through the quota."""

    def __init__(self, destination: _Destination, parts: tuple[str, ...]):
        self.destination = destination
        self.parts = parts
        self.parent = self

    def mkdir(self, *args, **kwargs):
        self.destination.mkdir(self.parts[:-1])

    def open(self, mode="wb"):
        return _SevenOutput(self.destination, self.parts)

    def touch(self):
        with self.destination.file(self.parts):
            pass


class _SevenOutput:
    def __init__(self, destination: _Destination, parts: tuple[str, ...]):
        self.destination = destination
        self.output = destination.file(parts)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.output.close()

    def write(self, data):
        return self.destination.write(self.output, data)

    def seek(self, offset):
        # py7zr seeks only after writing, before closing the output.
        return self.output.seek(offset)


def _seven_decompress(worker, fp, folder, output, size, compressed_size, src_end, q=None):
    remaining = size
    crc = 0
    decompressor = folder.get_decompressor(compressed_size)
    while remaining:
        before = fp.tell()
        data = decompressor.decompress(fp, min(remaining, _CHUNK))
        if not data:
            if fp.tell() >= src_end or fp.tell() == before:
                raise EOFError("Truncated 7z stream")
            continue
        if len(data) > remaining:
            _bad("Invalid 7z stream size")
        output.write(data)
        remaining -= len(data)
        crc = calculate_crc32(data, crc)
    if fp.tell() >= src_end and decompressor.crc is not None and not decompressor.check_crc():
        raise CrcError(decompressor.crc, decompressor.digest, None)
    return crc


def _validate_7z_coders(archive) -> None:
    streams = archive.header.main_streams
    if streams is None:
        return
    from py7zr.compressor import SupportedMethods

    filters = {lzma.FILTER_X86, lzma.FILTER_ARM, lzma.FILTER_ARMTHUMB,
               lzma.FILTER_POWERPC, lzma.FILTER_SPARC, lzma.FILTER_IA64, lzma.FILTER_DELTA}
    for folder in streams.unpackinfo.folders:
        compressors = 0
        for coder in folder.coders:
            method = SupportedMethods.get_filter_id(coder)
            if method in (lzma.FILTER_LZMA1, lzma.FILTER_LZMA2):
                compressors += 1
                properties = lzma._decode_filter_properties(method, coder["properties"])
                if properties["dict_size"] > _MAX_7Z_DICTIONARY:
                    _bad("7z dictionary exceeds the supported memory limit")
            elif coder["method"] == b"\x00":
                compressors += 1
            elif method not in filters:
                _bad("Unsupported 7z compression method")
        if compressors != 1:
            _bad("Unsupported 7z compression chain")


def _extract_7z_open(source, dest: _Destination) -> list[str]:
    from types import MethodType

    names = []
    with py7zr.SevenZipFile(source, "r", blocksize=_CHUNK) as archive:
        _validate_7z_coders(archive)
        declared_total = 0
        for entry in archive.files:
            name = entry.filename
            fmt = entry.st_fmt
            directory = entry.is_directory
            if entry.is_symlink or entry.is_junction or entry.is_socket or (
                fmt not in (None, 0, stat.S_IFDIR if directory else stat.S_IFREG)
            ):
                _bad("Unsupported 7z entry type")
            size = entry.uncompressed or 0
            if directory and size:
                _bad("Invalid directory size")
            declared_total += size
            if declared_total > dest.max_bytes:
                _quota()
            parts = dest.add(name, directory, size)
            names.append(name)
            if directory:
                dest.mkdir(parts)
            else:
                archive.worker.register_filelike(entry.id, _SevenTarget(dest, parts))
        archive.worker.decompress = MethodType(_seven_decompress, archive.worker)
        archive.worker.extract(archive.fp, None, parallel=False)
    return names


def _archive_child() -> None:
    """Run only after the subprocess has imposed resource limits."""
    request = json.load(sys.stdin)
    try:
        names = _extract_local(request["archive"], pathlib.Path(request["destination"]),
                               request["type"], request["max_bytes"], request["max_entries"])
        result = json.dumps({"names": names})
    except HTTPException as exc:
        result = json.dumps({"status": exc.status_code, "detail": exc.detail})
    except MemoryError:
        result = json.dumps({"status": 413, "detail": "Archive memory limit exceeded"})
    except OSError as exc:
        result = json.dumps({"errno": exc.errno, "detail": str(exc)})
    except Exception:
        result = json.dumps({"status": 400, "detail": "Invalid or unsafe archive"})
    if len(result) > _MAX_WORKER_RESULT:
        result = json.dumps({"status": 413, "detail": "Archive result limit exceeded"})
    print(result)


def _extract_isolated(path: str, extract_path: pathlib.Path, archive_type: str,
                      max_bytes: int, max_entries: int) -> list[str]:
    # Set limits before importing archive libraries or processing untrusted data.
    code = (
        "import ctypes,os,resource,signal,sys\n"
        "libc=ctypes.CDLL(None,use_errno=True)\n"
        "if sys.platform != 'linux' or libc.prctl(1,signal.SIGKILL,0,0,0) != 0: os._exit(1)\n"
        "if os.getppid() != int(sys.argv[2]): os._exit(1)\n"
        f"resource.setrlimit(resource.RLIMIT_AS,({_MAX_WORKER_MEMORY},{_MAX_WORKER_MEMORY}));"
        f"resource.setrlimit(resource.RLIMIT_CPU,({_MAX_WORKER_CPU},{_MAX_WORKER_CPU + 1}));"
        "resource.setrlimit(resource.RLIMIT_CORE,(0,0));"
        "sys.path.insert(0,sys.argv[1]);"
        "from hermesbaby.hermes.archive import _archive_child;_archive_child()"
    )
    request = json.dumps({"archive": path, "destination": str(extract_path),
                          "type": archive_type, "max_bytes": max_bytes, "max_entries": max_entries})
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code, str(pathlib.Path(__file__).resolve().parents[2]),
             str(os.getpid())],
            input=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=_MAX_WORKER_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=413, detail="Archive time limit exceeded") from exc
    if proc.returncode < 0:
        raise HTTPException(status_code=413, detail="Archive resource limit exceeded")
    if proc.returncode:
        _bad("Invalid or unsafe archive")
    try:
        result = json.loads(proc.stdout)
        if "status" in result:
            raise HTTPException(status_code=result["status"], detail=result["detail"])
        if "errno" in result:
            raise OSError(result["errno"], result["detail"])
        return result["names"]
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid archive extraction result") from exc


def _extract_local(
    archive_path: str,
    extract_path: pathlib.Path,
    archive_type: str,
    max_expanded_bytes: int,
    max_entries: int,
) -> list[str]:
    """Extract regular files and directories; return entry names in archive order."""
    if max_expanded_bytes < 0 or max_entries < 0:
        raise ValueError("Archive limits must be non-negative")
    if archive_type not in ("tar.gz", "zip", "7z"):
        _bad("Unsupported archive format")
    dest = None
    try:
        dest = _Destination(extract_path, max_expanded_bytes, max_entries,
                            "ZIP" if archive_type == "zip" else archive_type)
        if archive_type == "7z":
            with open(archive_path, "rb") as source:
                return _extract_7z_open(source, dest)
        names = []
        if archive_type == "tar.gz":
            with tarfile.open(archive_path, "r|gz") as archive:
                for entry in archive:
                    if not (entry.isfile() or entry.isdir()):
                        _bad("Unsupported tar entry type")
                    if entry.isdir() and entry.size:
                        _bad("Invalid directory size")
                    parts = dest.add(entry.name, entry.isdir(), entry.size)
                    names.append(entry.name)
                    if entry.isdir():
                        dest.mkdir(parts)
                    else:
                        source = archive.extractfile(entry)
                        if source is None:
                            _bad("Invalid tar entry")
                        with source:
                            dest.copy(source, parts)
        else:
            with zipfile.ZipFile(archive_path) as archive:
                for entry in archive.infolist():
                    if entry.orig_filename != entry.filename:
                        _bad("Invalid zip entry name")
                    mode = entry.external_attr >> 16 if entry.create_system == 3 else 0
                    kind = stat.S_IFMT(mode)
                    directory = entry.is_dir()
                    if (entry.external_attr & 0x400) or kind not in (
                        0, stat.S_IFDIR if directory else stat.S_IFREG
                    ):
                        _bad("Unsupported zip entry type")
                    if directory and entry.file_size:
                        _bad("Invalid directory size")
                    parts = dest.add(entry.filename, directory, entry.file_size)
                    names.append(entry.filename)
                    if directory:
                        dest.mkdir(parts)
                    else:
                        with archive.open(entry) as source:
                            dest.copy(source, parts)
        return names
    except HTTPException:
        raise
    except MemoryError:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EEXIST):
            raise HTTPException(status_code=400, detail=f"Unsafe path in {archive_type} archive") from exc
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid or unsafe archive") from exc
    finally:
        if dest is not None:
            os.close(dest.fd)


def extract_archive_file(
    archive_path: str,
    extract_path: pathlib.Path,
    archive_type: str,
    max_expanded_bytes: int,
    max_entries: int,
) -> list[str]:
    """Extract regular files and directories; return entry names in archive order."""
    if max_expanded_bytes < 0 or max_entries < 0:
        raise ValueError("Archive limits must be non-negative")
    if archive_type not in ("tar.gz", "zip", "7z"):
        _bad("Unsupported archive format")
    return _extract_isolated(archive_path, extract_path, archive_type, max_expanded_bytes, max_entries)
