import errno
import asyncio
import io
import json
import multiprocessing
import os
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

import hermesbaby.hermes.main as main
from hermesbaby.hermes.publication import publication_lock, state_directory
from hermesbaby.hermes.body_limit import UploadLimitMiddleware


@pytest.fixture
def site(tmp_path, monkeypatch):
    base = tmp_path / "public"
    base.mkdir()
    monkeypatch.setattr(main.settings, "base_directory", str(base))
    monkeypatch.setattr(main.settings, "api_token", None)
    monkeypatch.setattr(main, "url_pattern", None)
    return base


def archive(content="new"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("index.html", content)
    return data.getvalue()


def upload(client, path, data):
    return client.put(path, files={"file": ("site.zip", data, "application/zip")})


def test_invalid_and_oversized_archives_preserve_site(site, monkeypatch):
    target = site / "site"
    target.mkdir()
    (target / "index.html").write_text("old")
    client = TestClient(main.app)
    assert upload(client, "/site", b"invalid").status_code == 400
    monkeypatch.setattr(main.settings, "max_expanded_bytes", 2)
    assert upload(client, "/site", archive()).status_code == 413
    assert (target / "index.html").read_text() == "old"
    assert sorted(p.name for p in state_directory(site).iterdir()) == ["lock"]


def test_disk_full_during_extraction_preserves_site(site, monkeypatch):
    target = site / "site"
    target.mkdir()
    (target / "index.html").write_text("old")

    def fail(*args):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(main, "extract_zip", fail)
    assert upload(TestClient(main.app), "/site", archive()).status_code == 507
    assert (target / "index.html").read_text() == "old"
    assert sorted(p.name for p in state_directory(site).iterdir()) == ["lock"]


def test_recovery_restores_backup_and_removes_unpublished_files(site):
    state = state_directory(site)
    state.mkdir()
    (state / "previous").mkdir()
    (state / "previous" / "index.html").write_text("old")
    (state / "journal.json").write_text(json.dumps({"target": "project/site"}))
    (state / "staging-interrupted").mkdir()
    with publication_lock(site):
        assert (site / "project/site/index.html").read_text() == "old"
    assert sorted(p.name for p in state.iterdir()) == ["lock"]


def test_recovery_keeps_promoted_target(site):
    target = site / "site"
    target.mkdir()
    (target / "index.html").write_text("new")
    state = state_directory(site)
    state.mkdir()
    (state / "previous").mkdir()
    (state / "previous" / "index.html").write_text("old")
    (state / "journal.json").write_text(json.dumps({"target": "site"}))
    with publication_lock(site):
        assert (target / "index.html").read_text() == "new"
    assert sorted(p.name for p in state.iterdir()) == ["lock"]


def test_mutations_serialize_and_health_remains_responsive(site, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = main.extract_zip

    def slow(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(main, "extract_zip", slow)
    client = TestClient(main.app)
    results = {}
    put = threading.Thread(target=lambda: results.setdefault("put", upload(client, "/project/site", archive())))
    delete = threading.Thread(target=lambda: results.setdefault("delete", client.delete("/project")))
    put.start()
    assert entered.wait(5)
    delete.start()
    time.sleep(0.1)
    assert delete.is_alive()
    assert client.get("/health").status_code == 200
    release.set()
    put.join(5)
    delete.join(5)
    assert results["put"].status_code == results["delete"].status_code == 200
    assert not (site / "project").exists()


def test_canonical_authorization_and_root_alias(site, monkeypatch):
    (site / "allowed").mkdir()
    (site / "restricted").mkdir()
    (site / "allowed" / "alias").symlink_to(site / "restricted", target_is_directory=True)
    (site / "alias").symlink_to(site, target_is_directory=True)
    monkeypatch.setattr(main, "url_pattern", main.re.compile(r"^/allowed/"))
    client = TestClient(main.app)
    assert upload(client, "/allowed/alias/site", archive()).status_code == 403
    monkeypatch.setattr(main, "url_pattern", None)
    assert client.delete("/alias").status_code == 400
    assert upload(client, "/alias", archive()).status_code == 400
    assert site.exists()


def test_readiness_checks_storage(site):
    client = TestClient(main.app)
    assert client.get("/ready").status_code == 200
    os.rmdir(site)
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 503


def test_streaming_body_limit_without_content_length(tmp_path):
    called = []
    sent = []
    messages = iter([
        {"type": "http.request", "body": b"1234", "more_body": True},
        {"type": "http.request", "body": b"5678", "more_body": False},
    ])

    async def app(scope, receive, send):
        called.append(True)

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    middleware = UploadLimitMiddleware(app, 6, str(tmp_path))
    asyncio.run(middleware({"type": "http", "method": "PUT", "headers": []}, receive, send))
    assert not called
    assert sent[0]["status"] == 413
    assert not list(tmp_path.iterdir())


def test_streaming_body_replay_preserves_multiple_chunks(tmp_path):
    sent = []
    received = []
    messages = iter([
        {"type": "http.request", "body": b"a" * 70000, "more_body": True},
        {"type": "http.request", "body": b"b" * 70000, "more_body": False},
    ])

    async def app(scope, receive, send):
        while True:
            message = await receive()
            received.append(message["body"])
            if not message["more_body"]:
                break

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    middleware = UploadLimitMiddleware(app, 150000, str(tmp_path))
    asyncio.run(middleware({"type": "http", "method": "PUT", "headers": []}, receive, send))
    assert b"".join(received) == b"a" * 70000 + b"b" * 70000
    assert not list(tmp_path.iterdir())


def _interrupted_publish(base):
    from hermesbaby.hermes import publication

    original = publication.os.replace

    def interrupt(source, target):
        original(source, target)
        if str(target).endswith("/previous"):
            os._exit(37)

    publication.os.replace = interrupt
    with publication.publication_lock(base) as state:
        staging = publication.new_staging(state)
        (staging / "index.html").write_text("new")
        publication.promote(base, base / "site", staging, state)


def test_process_death_during_promotion_recovers(site):
    target = site / "site"
    target.mkdir()
    (target / "index.html").write_text("old")
    process = multiprocessing.get_context("fork").Process(target=_interrupted_publish, args=(site,))
    process.start()
    process.join(5)
    assert process.exitcode == 37
    assert not target.exists()
    with publication_lock(site):
        assert (target / "index.html").read_text() == "old"
    assert sorted(p.name for p in state_directory(site).iterdir()) == ["lock"]
