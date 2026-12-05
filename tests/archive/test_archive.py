import io
import os
import pathlib
import stat
import tarfile
import zipfile

import py7zr
import pytest
from fastapi import HTTPException

from hermesbaby.hermes.archive import extract_archive_file


def make_archive(path, kind, entries):
    if kind == "tar.gz":
        with tarfile.open(path, "w:gz") as archive:
            for name, data in entries:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    elif kind == "zip":
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in entries:
                archive.writestr(name, data)
    else:
        with py7zr.SevenZipFile(path, "w") as archive:
            for name, data in entries:
                archive.writestr(data, name)


def extract(path, destination, kind, size=100, entries=10):
    return extract_archive_file(str(path), destination, kind, size, entries)


@pytest.mark.parametrize("kind", ["tar.gz", "zip", "7z"])
def test_extract_and_quotas(tmp_path, kind):
    archive = tmp_path / "archive"
    make_archive(archive, kind, [("dir/a", b"abc"), ("b", b"de")])
    target = tmp_path / "out"
    assert extract(archive, target, kind, size=5, entries=2) == ["dir/a", "b"]
    assert (target / "dir/a").read_bytes() == b"abc"
    assert (target / "b").read_bytes() == b"de"
    for size, entries in [(4, 2), (5, 1)]:
        with pytest.raises(HTTPException) as exc:
            extract(archive, tmp_path / f"out-{size}-{entries}", kind, size, entries)
        assert exc.value.status_code == 413


@pytest.mark.parametrize("kind", ["tar.gz", "zip", "7z"])
def test_empty_file_and_zero_quotas(tmp_path, kind):
    archive = tmp_path / "archive"
    make_archive(archive, kind, [("empty", b"")])
    assert extract(archive, tmp_path / "out", kind, size=0, entries=1) == ["empty"]
    assert (tmp_path / "out/empty").read_bytes() == b""
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "other", kind, size=0, entries=0)
    assert exc.value.status_code == 413


@pytest.mark.parametrize("kind", ["tar.gz", "zip"])
@pytest.mark.parametrize("name", ["../escape", "/absolute", "a/../../escape", "C:/file", r"a\..\escape"])
def test_unsafe_names(tmp_path, kind, name):
    archive = tmp_path / "archive"
    make_archive(archive, kind, [(name, b"bad")])
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "out", kind)
    assert exc.value.status_code == 400
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("kind", ["tar.gz", "zip", "7z"])
def test_existing_symlink_cannot_escape(tmp_path, kind):
    archive = tmp_path / "archive"
    make_archive(archive, kind, [("link/file", b"bad")])
    out = tmp_path / "out"
    out.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (out / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(HTTPException) as exc:
        extract(archive, out, kind)
    assert exc.value.status_code == 400
    assert not (outside / "file").exists()


@pytest.mark.parametrize("entry_type", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE])
def test_tar_special_types(tmp_path, entry_type):
    archive = tmp_path / "archive"
    with tarfile.open(archive, "w:gz") as tar:
        entry = tarfile.TarInfo("link")
        entry.type = entry_type
        entry.linkname = "target"
        tar.addfile(entry)
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "out", "tar.gz")
    assert exc.value.status_code == 400


@pytest.mark.parametrize("mode", [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR, stat.S_IFSOCK])
def test_zip_special_types(tmp_path, mode):
    archive = tmp_path / "archive"
    with zipfile.ZipFile(archive, "w") as zip_file:
        entry = zipfile.ZipInfo("link")
        entry.create_system = 3
        entry.external_attr = (mode | 0o777) << 16
        zip_file.writestr(entry, "target")
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "out", "zip")
    assert exc.value.status_code == 400


def test_7z_symlink(tmp_path):
    (tmp_path / "target").write_text("content")
    (tmp_path / "link").symlink_to("target")
    archive = tmp_path / "archive"
    with py7zr.SevenZipFile(archive, "w", dereference=False) as seven:
        seven.write(tmp_path / "link", "link")
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "out", "7z")
    assert exc.value.status_code == 400


@pytest.mark.parametrize("kind", ["tar.gz", "zip", "7z"])
def test_malformed(tmp_path, kind):
    archive = tmp_path / "archive"
    archive.write_bytes(b"not an archive")
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "out", kind)
    assert exc.value.status_code == 400


@pytest.mark.parametrize("kind", ["tar.gz", "zip"])
def test_duplicate_normalized_names_rejected(tmp_path, kind):
    archive = tmp_path / "archive"
    make_archive(archive, kind, [("a", b"1"), ("./a", b"2")])
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "out", kind)
    assert exc.value.status_code == 400


def test_enforces_actual_bytes_even_if_metadata_lies(tmp_path):
    from hermesbaby.hermes.archive import _Destination

    dest = _Destination(tmp_path / "out", 3, 1)
    try:
        parts = dest.add("file", False, 1)
        with pytest.raises(HTTPException) as exc:
            dest.copy(io.BytesIO(b"1234"), parts)
        assert exc.value.status_code == 413
        assert (tmp_path / "out/file").stat().st_size <= 3
    finally:
        os.close(dest.fd)


def test_7z_encoded_header_supported(tmp_path):
    archive = tmp_path / "archive"
    with py7zr.SevenZipFile(archive, "w") as seven:
        seven.writestr(b"content", "file")
    assert extract(archive, tmp_path / "out", "7z") == ["file"]
    assert (tmp_path / "out/file").read_bytes() == b"content"


def test_7z_large_output_crosses_chunks(tmp_path):
    archive = tmp_path / "archive"
    data = b"x" * 200_000
    make_archive(archive, "7z", [("large", data)])
    assert extract(archive, tmp_path / "out", "7z", size=len(data)) == ["large"]
    assert (tmp_path / "out/large").read_bytes() == data


def test_7z_rejects_large_dictionary():
    import lzma
    from types import SimpleNamespace
    from hermesbaby.hermes.archive import _validate_7z_coders

    props = lzma._encode_filter_properties({"id": lzma.FILTER_LZMA2, "dict_size": 128 * 1024 * 1024})
    folder = SimpleNamespace(coders=[{"method": b"!", "properties": props}])
    archive = SimpleNamespace(header=SimpleNamespace(
        main_streams=SimpleNamespace(unpackinfo=SimpleNamespace(folders=[folder]))
    ))
    with pytest.raises(HTTPException) as exc:
        _validate_7z_coders(archive)
    assert exc.value.status_code == 400


def test_7z_huge_file_count_is_memory_limited(tmp_path):
    import struct
    import zlib

    header = b"\x01\x05\xff" + struct.pack("<Q", 1_000_000_000) + b"\x00\x00"
    start = struct.pack("<QQI", 0, len(header), zlib.crc32(header))
    archive = tmp_path / "archive"
    archive.write_bytes(b"7z\xbc\xaf\x27\x1c\x00\x04" +
                        struct.pack("<I", zlib.crc32(start)) + start + header)
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "out", "7z")
    assert exc.value.status_code == 413


def test_zip_central_directory_memory_limited(tmp_path):
    import struct

    size = 600 * 1024 * 1024
    archive = tmp_path / "archive"
    with archive.open("wb") as stream:
        stream.seek(size)
        stream.write(struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, size, 0, 0))
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "out", "zip")
    assert exc.value.status_code == 413


def test_tar_pax_header_memory_limited(tmp_path):
    import gzip

    size = 550 * 1024 * 1024
    archive = tmp_path / "archive"
    pax = tarfile.TarInfo("pax")
    pax.type = tarfile.XHDTYPE
    pax.size = size
    chunk = b"0" * (1024 * 1024)
    with gzip.open(archive, "wb", compresslevel=1) as stream:
        stream.write(pax.tobuf())
        for _ in range(size // len(chunk)):
            stream.write(chunk)
    with pytest.raises(HTTPException) as exc:
        extract(archive, tmp_path / "out", "tar.gz")
    assert exc.value.status_code == 413


@pytest.mark.skipif(not os.path.isdir("/proc/self/task"), reason="Linux-specific process lifecycle test")
def test_worker_dies_with_parent(tmp_path):
    import subprocess
    import sys
    import time

    fifo = tmp_path / "archive"
    os.mkfifo(fifo)
    script = (
        "import pathlib,sys; from hermesbaby.hermes.archive import extract_archive_file;"
        "extract_archive_file(sys.argv[1], pathlib.Path(sys.argv[2]), 'zip', 100, 10)"
    )
    parent = subprocess.Popen([sys.executable, "-c", script, str(fifo), str(tmp_path / "out")])
    child_pid = None
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            children = pathlib.Path(f"/proc/{parent.pid}/task/{parent.pid}/children").read_text().split()
            if children and (tmp_path / "out").exists():
                child_pid = int(children[0])
                break
            time.sleep(0.05)
        assert child_pid is not None
        parent.kill()
        parent.wait(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                status = pathlib.Path(f"/proc/{child_pid}/status").read_text()
            except FileNotFoundError:
                break
            if "\nState:\tZ" in status:
                break
            time.sleep(0.05)
        else:
            pytest.fail("archive worker survived its parent")
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


def test_worker_disk_error_is_propagated(tmp_path, monkeypatch):
    import errno
    import subprocess

    def failed(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout='{"errno": 28, "detail": "disk full"}')

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(OSError) as exc:
        extract(tmp_path / "archive", tmp_path / "out", "zip")
    assert exc.value.errno == errno.ENOSPC
