import contextlib
import fcntl
import json
import os
import pathlib
import shutil
import tempfile


def state_directory(base: pathlib.Path) -> pathlib.Path:
    return base.parent / f".{base.name}.hermes-state"


def remove_path(path: pathlib.Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def recover(base: pathlib.Path, state: pathlib.Path) -> None:
    journal = state / "journal.json"
    backup = state / "previous"
    if journal.exists():
        record = json.loads(journal.read_text())
        relative = pathlib.PurePosixPath(record["target"])
        if relative.is_absolute() or ".." in relative.parts:
            raise RuntimeError("Invalid publication recovery journal")
        target = base.joinpath(*relative.parts)
        if backup.exists() or backup.is_symlink():
            if not target.exists() and not target.is_symlink():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(backup, target)
            else:
                remove_path(backup)
        journal.unlink()
    elif backup.exists() or backup.is_symlink():
        raise RuntimeError("Publication backup exists without a recovery journal")
    for path in state.glob("staging-*"):
        remove_path(path)
    for path in state.glob("upload-*"):
        remove_path(path)
    (state / "journal.tmp").unlink(missing_ok=True)


@contextlib.contextmanager
def publication_lock(base: pathlib.Path):
    state = state_directory(base)
    if state.is_symlink():
        raise RuntimeError("Publication state directory must not be a symlink")
    state.mkdir(mode=0o700, exist_ok=True)
    if not state.is_dir() or state.stat().st_uid != os.geteuid():
        raise RuntimeError("Publication state directory must be owned by the service user")
    os.chmod(state, 0o700)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            recover(base, state)
            if base.exists() and base.stat().st_dev != state.stat().st_dev:
                raise RuntimeError("Publication state and base directory must be on the same filesystem")
            yield state
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def promote(base: pathlib.Path, target: pathlib.Path, staging: pathlib.Path, state: pathlib.Path) -> None:
    journal = state / "journal.json"
    temporary = state / "journal.tmp"
    temporary.write_text(json.dumps({"target": target.relative_to(base).as_posix()}))
    os.replace(temporary, journal)
    try:
        if target.exists() or target.is_symlink():
            os.replace(target, state / "previous")
        os.replace(staging, target)
    except Exception:
        recover(base, state)
        raise
    recover(base, state)


def new_staging(state: pathlib.Path) -> pathlib.Path:
    path = pathlib.Path(tempfile.mkdtemp(prefix="staging-", dir=state))
    path.chmod(0o755)
    return path
