import errno
import hmac
import importlib.metadata
import logging
import os
import pathlib
import re
import shutil
import tempfile
from typing import Annotated, List, Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field
from pydantic_settings import BaseSettings
from starlette.concurrency import run_in_threadpool

from .archive import extract_archive_file
from .body_limit import UploadLimitMiddleware
from .publication import new_staging, promote, publication_lock, remove_path

__version__ = importlib.metadata.version("hermesbaby.hermes")


class Settings(BaseSettings):
    """Configuration settings for Hermes API"""
    base_directory: str
    api_token: Optional[str] = None
    temp_directory: Optional[str] = None
    url_regex: Optional[str] = None
    max_upload_bytes: int = Field(default=1073741824, gt=0)
    max_expanded_bytes: int = Field(default=4294967296, gt=0)
    max_archive_entries: int = Field(default=10000, gt=0)

    model_config = {"env_prefix": "HERMES_", "case_sensitive": False}


settings = Settings()
try:
    url_pattern = re.compile(settings.url_regex) if settings.url_regex else None
except re.error as e:
    raise RuntimeError(f"Invalid HERMES_URL_REGEX: {str(e)}")

app = FastAPI(title="Hermes API", version=__version__)
app.add_middleware(UploadLimitMiddleware, limit=settings.max_upload_bytes,
                   temp_directory=settings.temp_directory)
security = HTTPBearer(auto_error=False)


def ensure_path_allowed(path: str) -> None:
    if url_pattern and not url_pattern.match(f"/{path.lstrip('/')}"):
        raise HTTPException(status_code=403, detail=f"URL '/{path.lstrip('/')}' not permitted by HERMES_URL_REGEX")


def get_archive_type(filename: str) -> str:
    filename_lower = (filename or "").lower()
    if filename_lower.endswith((".tar.gz", ".tgz")):
        return "tar.gz"
    if filename_lower.endswith(".zip"):
        return "zip"
    if filename_lower.endswith(".7z"):
        return "7z"
    return "unknown"


def remove_empty_parent_directories(target_path: pathlib.Path, base_path: pathlib.Path) -> List[str]:
    removed_dirs = []
    current = target_path.parent
    while current != base_path and base_path in current.parents:
        try:
            current.rmdir()
            removed_dirs.append(str(current))
            current = current.parent
        except OSError:
            break
    return removed_dirs


def extract_tar_gz(temp_file_path: str, extract_path: pathlib.Path) -> List[str]:
    return extract_archive_file(temp_file_path, extract_path, "tar.gz",
                                settings.max_expanded_bytes, settings.max_archive_entries)


def extract_zip(temp_file_path: str, extract_path: pathlib.Path) -> List[str]:
    return extract_archive_file(temp_file_path, extract_path, "zip",
                                settings.max_expanded_bytes, settings.max_archive_entries)


def extract_7z(temp_file_path: str, extract_path: pathlib.Path) -> List[str]:
    return extract_archive_file(temp_file_path, extract_path, "7z",
                                settings.max_expanded_bytes, settings.max_archive_entries)


async def verify_api_token(
    authorization: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)] = None,
    x_api_token: Annotated[Optional[str], Header(alias="X-API-Token")] = None
) -> None:
    if not settings.api_token:
        return
    provided_token = authorization.credentials if authorization and authorization.credentials else x_api_token
    if not provided_token:
        raise HTTPException(status_code=401, detail="API token required. Provide via 'Authorization: ******' or 'X-API-Token: <token>' header.",
                            headers={"WWW-Authenticate": "Bearer"})
    if not hmac.compare_digest(provided_token.encode("utf-8"), settings.api_token.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid API token", headers={"WWW-Authenticate": "Bearer"})


def base_directory() -> pathlib.Path:
    base = pathlib.Path(os.path.abspath(settings.base_directory))
    if base == pathlib.Path(base.anchor) or base.is_symlink():
        raise HTTPException(status_code=400, detail="Base directory cannot be the filesystem root or a symlink")
    return base.parent.resolve() / base.name


def destination(base: pathlib.Path, path: str, *, delete: bool = False) -> pathlib.Path:
    target = (base / path.lstrip("/")).resolve()
    if target != base and base not in target.parents:
        raise HTTPException(status_code=400, detail="Invalid path: must reside within the configured base directory")
    if target == base and (delete or path.strip("/")):
        raise HTTPException(status_code=400, detail="Cannot use an alias for the base directory")
    ensure_path_allowed("" if target == base else target.relative_to(base).as_posix())
    return target


def check_storage(base: pathlib.Path) -> None:
    if not base.is_dir():
        raise HTTPException(status_code=500, detail=f"Base directory does not exist: {settings.base_directory}. Please ensure the directory is properly mounted and accessible.")
    if not os.access(base, os.W_OK | os.X_OK):
        raise HTTPException(status_code=500, detail=f"Base directory is not writable: {settings.base_directory}. Please check directory permissions.")
    temp = pathlib.Path(settings.temp_directory) if settings.temp_directory else None
    if temp and (not temp.is_dir() or not os.access(temp, os.W_OK | os.X_OK)):
        raise HTTPException(status_code=500, detail=f"Temporary directory does not exist or is not writable: {temp}")


@app.get("/health")
async def health():
    return {"status": "ok", "service": "hermes", "version": __version__}


def storage_ready():
    base = base_directory()
    with publication_lock(base) as state:
        check_storage(base)
        with tempfile.TemporaryFile(dir=base), tempfile.TemporaryFile(dir=state):
            pass
        if settings.temp_directory:
            with tempfile.TemporaryFile(dir=settings.temp_directory):
                pass


@app.get("/ready")
async def ready():
    try:
        await run_in_threadpool(storage_ready)
    except Exception:
        raise HTTPException(status_code=503, detail="Storage is unavailable")
    return {"status": "ready", "service": "hermes", "version": __version__}


@app.on_event("startup")
async def recover_on_startup():
    # Leave liveness available when storage is unavailable; readiness reports it.
    try:
        await run_in_threadpool(storage_ready)
    except Exception as e:
        logging.getLogger("hermes").warning("Storage recovery/readiness failed at startup: %s", e)


def publish(path: str, file: UploadFile):
    base = base_directory()
    staging = None
    upload = None
    try:
        with publication_lock(base) as state:
            check_storage(base)
            target = destination(base, path)
            archive_type = get_archive_type(file.filename)
            if archive_type == "unknown":
                raise HTTPException(status_code=400, detail="File must be a supported archive format: .tar.gz, .tgz, .zip, or .7z")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(prefix="upload-", dir=state, delete=False) as out:
                upload = pathlib.Path(out.name)
                size = 0
                while True:
                    chunk = file.file.read(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > settings.max_upload_bytes:
                        raise HTTPException(status_code=413, detail="Upload exceeds configured limit")
                    out.write(chunk)
            staging = new_staging(state)
            extracted = {"tar.gz": extract_tar_gz, "zip": extract_zip, "7z": extract_7z}[archive_type](str(upload), staging)
            names = [item.name for item in staging.iterdir()]
            promote(base, target, staging, state)
            staging = None
            return {"endpoint": f"/{path}", "method": "PUT", "created_path": str(target),
                    "status": "extracted", "archive_type": archive_type, "filename": file.filename,
                    "file_size": size, "extracted_items": names, "total_extracted_paths": len(extracted)}
    except HTTPException:
        raise
    except OSError as e:
        status = 507 if e.errno in (errno.ENOSPC, errno.EDQUOT) else 500
        raise HTTPException(status_code=status, detail=f"Failed to extract archive: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to extract archive: {str(e)}")
    finally:
        if upload:
            upload.unlink(missing_ok=True)
        if staging and staging.exists():
            remove_path(staging)


@app.put("/{path:path}")
async def extract_archive(path: str, file: UploadFile = File(...), _: None = Depends(verify_api_token)):
    return await run_in_threadpool(publish, path, file)


def delete_target(path: str):
    base = base_directory()
    try:
        with publication_lock(base):
            check_storage(base)
            target = destination(base, path, delete=True)
            if not target.exists():
                raise HTTPException(status_code=404, detail=f"Path not found: /{path}")
            deleted_type = "directory" if target.is_dir() else "file"
            remove_path(target)
            removed = remove_empty_parent_directories(target, base)
            result = {"endpoint": f"/{path}", "method": "DELETE", "deleted_path": str(target),
                      "status": "deleted", "deleted_type": deleted_type}
            if removed:
                result["removed_empty_parents"] = removed
            return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete path: {str(e)}")


@app.delete("/{path:path}")
async def delete_path(path: str, _: None = Depends(verify_api_token)):
    return await run_in_threadpool(delete_target, path)
