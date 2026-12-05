from fastapi import FastAPI, Request, HTTPException, File, UploadFile, Depends, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import os
import pathlib
import importlib.metadata
import tarfile
import zipfile
import shutil
import tempfile
import re
from typing import Optional, Annotated, Tuple, List
from pydantic_settings import BaseSettings
import py7zr

__version__ = importlib.metadata.version("hermesbaby.hermes")


class Settings(BaseSettings):
    """Configuration settings for Hermes API"""
    base_directory: str  # Required field with no default
    # Optional API token for securing PUT requests
    api_token: Optional[str] = None
    # Optional temporary directory for uploaded files (defaults to base_directory if not set)
    temp_directory: Optional[str] = None
    # Optional regex restricting allowed request URL paths
    url_regex: Optional[str] = None

    model_config = {
        "env_prefix": "HERMES_",
        "case_sensitive": False
    }


# Initialize settings - this will raise an error if HERMES_BASE_DIRECTORY is not set
settings = Settings()

# Compile the optional URL restriction regex at startup to fail fast on misconfiguration
try:
    url_pattern = re.compile(
        settings.url_regex) if settings.url_regex else None
except re.error as e:
    raise RuntimeError(f"Invalid HERMES_URL_REGEX: {str(e)}")

app = FastAPI(title="Hermes API", version=__version__)

# Security scheme for API token
security = HTTPBearer(auto_error=False)


def ensure_path_allowed(path: str) -> None:
    """Validate request path against configured HERMES_URL_REGEX if present"""
    if not url_pattern:
        return

    request_path = f"/{path.lstrip('/')}"
    if not url_pattern.match(request_path):
        raise HTTPException(
            status_code=403,
            detail=f"URL '{request_path}' not permitted by HERMES_URL_REGEX"
        )


def get_archive_type(filename: str) -> str:
    """Determine the archive type from filename extension"""
    if not filename:
        return "unknown"

    filename_lower = filename.lower()
    if filename_lower.endswith('.tar.gz') or filename_lower.endswith('.tgz'):
        return "tar.gz"
    elif filename_lower.endswith('.zip'):
        return "zip"
    elif filename_lower.endswith('.7z'):
        return "7z"
    else:
        return "unknown"


def validate_archive_paths(paths: List[str], archive_type: str) -> None:
    """Validate that archive paths are safe to extract"""
    for path in paths:
        # Check for absolute paths
        if os.path.isabs(path):
            raise HTTPException(
                status_code=400,
                detail=f"Unsafe path in {archive_type} archive: {path} (absolute path)"
            )

        # Check for directory traversal
        if '..' in path or path.startswith('../'):
            raise HTTPException(
                status_code=400,
                detail=f"Unsafe path in {archive_type} archive: {path} (directory traversal)"
            )


def remove_empty_parent_directories(target_path: pathlib.Path, base_path: pathlib.Path) -> List[str]:
    """
    Remove empty parent directories from target up to (but not including) base.
    
    Walks up from the target path's parent directory, removing empty directories
    until it encounters a non-empty directory or reaches the base directory.
    
    Args:
        target_path: The path that was just deleted
        base_path: The base directory (will not be deleted)
    
    Returns:
        List of directory paths that were removed
    """
    removed_dirs = []
    current = target_path.parent
    
    # Walk up the directory tree
    while current != base_path and base_path in current.parents:
        # Check if directory is empty
        try:
            if current.exists() and current.is_dir():
                # Check if directory has any contents
                if not any(current.iterdir()):
                    # Directory is empty, safe to remove
                    current.rmdir()
                    removed_dirs.append(str(current))
                    current = current.parent
                else:
                    # Directory has contents, stop here
                    break
            else:
                # Directory doesn't exist or isn't a directory, stop
                break
        except (PermissionError, OSError):
            # If we can't remove or check the directory, stop trying
            break
    
    return removed_dirs


def extract_tar_gz(temp_file_path: str, extract_path: pathlib.Path) -> List[str]:
    """Extract tar.gz archive and return list of extracted items"""
    extracted_items = []

    with tarfile.open(temp_file_path, 'r:gz') as tar:
        # Get all member names for security validation
        member_names = [member.name for member in tar.getmembers()]
        validate_archive_paths(member_names, "tar.gz")

        # Extract all contents to the target directory
        tar.extractall(path=extract_path, filter='data')
        extracted_items = member_names

    return extracted_items


def extract_zip(temp_file_path: str, extract_path: pathlib.Path) -> List[str]:
    """Extract ZIP archive and return list of extracted items"""
    extracted_items = []

    with zipfile.ZipFile(temp_file_path, 'r') as zip_file:
        # Get all file names for security validation
        file_names = zip_file.namelist()
        validate_archive_paths(file_names, "ZIP")

        # Extract all contents to the target directory
        zip_file.extractall(path=extract_path)
        extracted_items = file_names

    return extracted_items


def extract_7z(temp_file_path: str, extract_path: pathlib.Path) -> List[str]:
    """Extract 7z archive and return list of extracted items"""
    extracted_items = []

    with py7zr.SevenZipFile(temp_file_path, mode='r') as archive:
        # Get all file names for security validation
        file_names = archive.getnames()
        validate_archive_paths(file_names, "7z")

        # Extract all contents to the target directory
        archive.extractall(path=extract_path)
        extracted_items = file_names

    return extracted_items


async def verify_api_token(
    authorization: Annotated[Optional[HTTPAuthorizationCredentials], Depends(
        security)] = None,
    x_api_token: Annotated[Optional[str], Header(alias="X-API-Token")] = None
) -> None:
    """
    Verify API token if configured.

    Accepts token via:
    1. Authorization: Bearer <token>
    2. X-API-Token: <token>

    Raises HTTPException if token is required but invalid/missing.
    """
    # If no API token is configured, allow all requests
    if not settings.api_token:
        return

    # Extract token from either Authorization header or X-API-Token header
    provided_token = None
    if authorization and authorization.credentials:
        provided_token = authorization.credentials
    elif x_api_token:
        provided_token = x_api_token

    # If token is required but not provided, raise 401
    if not provided_token:
        raise HTTPException(
            status_code=401,
            detail="API token required. Provide via 'Authorization: Bearer <token>' or 'X-API-Token: <token>' header.",
            headers={"WWW-Authenticate": "Bearer"}
        )

    # Verify token matches configured token
    if provided_token != settings.api_token:
        raise HTTPException(
            status_code=401,
            detail="Invalid API token",
            headers={"WWW-Authenticate": "Bearer"}
        )


@app.get("/health")
async def health():
    return {"status": "ok", "service": "hermes", "version": __version__}


@app.put("/{path:path}")
async def extract_archive(
    path: str,
    file: UploadFile = File(...),
    _: None = Depends(verify_api_token)
):
    """Accept PUT requests with archive files (tar.gz, .tgz, .zip, .7z) and extract them to the specified path"""
    temp_file_path = None
    staging_path = None
    backup_path = None
    backup_holder = None
    backup_moved = False

    try:
        ensure_path_allowed(path)
        # Resolve the target and ensure it remains under the configured base directory.
        base_path = pathlib.Path(settings.base_directory).resolve()
        full_path = (base_path / path.lstrip('/')).resolve()
        if full_path != base_path and base_path not in full_path.parents:
            raise HTTPException(
                status_code=400,
                detail="Invalid path: must reside within the configured base directory"
            )
        if full_path == pathlib.Path(full_path.anchor):
            raise HTTPException(
                status_code=400,
                detail="Cannot replace the filesystem root"
            )

        # Determine archive type and validate
        archive_type = get_archive_type(file.filename)
        if archive_type == "unknown":
            raise HTTPException(
                status_code=400,
                detail="File must be a supported archive format: .tar.gz, .tgz, .zip, or .7z"
            )

        # Validate that the base directory exists and is writable
        if not base_path.exists():
            raise HTTPException(
                status_code=500,
                detail=f"Base directory does not exist: {settings.base_directory}. Please ensure the directory is properly mounted and accessible."
            )

        if not os.access(base_path, os.W_OK):
            raise HTTPException(
                status_code=500,
                detail=f"Base directory is not writable: {settings.base_directory}. Please check directory permissions."
            )

        # Validate that the temp directory exists and is writable
        temp_dir = settings.temp_directory or settings.base_directory
        temp_path = pathlib.Path(temp_dir)
        if not temp_path.exists():
            raise HTTPException(
                status_code=500,
                detail=f"Temporary directory does not exist: {temp_dir}. Please ensure the directory is properly mounted and accessible."
            )

        if not os.access(temp_path, os.W_OK):
            raise HTTPException(
                status_code=500,
                detail=f"Temporary directory is not writable: {temp_dir}. Please check directory permissions."
            )

        # Create the parent directory so the staging directory is on the same filesystem.
        try:
            full_path.parent.mkdir(parents=True, exist_ok=True)
        except PermissionError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Permission denied creating directory: {full_path.parent}. Error: {str(e)}. Please check directory permissions and ensure the container has write access."
            )

        # Determine appropriate file suffix for temporary file
        suffix_map = {
            "tar.gz": ".tar.gz",
            "zip": ".zip",
            "7z": ".7z"
        }
        temp_suffix = suffix_map.get(archive_type, ".tmp")

        # Create a temporary file to save the uploaded archive
        # Use the configured temp directory or fall back to base directory to avoid container /tmp space issues
        temp_dir = settings.temp_directory or settings.base_directory
        with tempfile.NamedTemporaryFile(delete=False, suffix=temp_suffix, dir=temp_dir) as temp_file:
            # Read and write the uploaded file content
            content = await file.read()
            temp_file.write(content)
            temp_file_path = temp_file.name

        staging_parent = full_path.parent if full_path != base_path else base_path.parent
        staging_path = pathlib.Path(tempfile.mkdtemp(
            prefix=f".{full_path.name}.staging-", dir=staging_parent))
        staging_path.chmod(0o755)

        # Extract and validate the complete archive before changing the destination.
        if archive_type == "tar.gz":
            extracted_paths = extract_tar_gz(temp_file_path, staging_path)
        elif archive_type == "zip":
            extracted_paths = extract_zip(temp_file_path, staging_path)
        elif archive_type == "7z":
            extracted_paths = extract_7z(temp_file_path, staging_path)
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported archive format: {archive_type}"
            )

        extracted_items = list(staging_path.iterdir())
        extracted_names = [item.name for item in extracted_items]

        # Keep the previous deployment available for rollback if promotion fails.
        if full_path.exists() or full_path.is_symlink():
            backup_holder = pathlib.Path(tempfile.mkdtemp(
                prefix=f".{full_path.name}.backup-", dir=staging_parent))
            backup_path = backup_holder / "previous"
            if full_path == base_path and temp_file_path:
                os.unlink(temp_file_path)
                temp_file_path = None
            os.replace(full_path, backup_path)
            backup_moved = True

        try:
            os.replace(staging_path, full_path)
            staging_path = None
        except Exception:
            if backup_moved:
                os.replace(backup_path, full_path)
                backup_moved = False
            raise

        if backup_moved:
            if backup_path.is_dir() and not backup_path.is_symlink():
                shutil.rmtree(backup_path, ignore_errors=True)
            else:
                backup_path.unlink(missing_ok=True)
            backup_moved = False
            backup_holder.rmdir()
            backup_holder = None

        return {
            "endpoint": f"/{path}",
            "method": "PUT",
            "created_path": str(full_path),
            "status": "extracted",
            "archive_type": archive_type,
            "filename": file.filename,
            "file_size": len(content),
            "extracted_items": extracted_names,
            "total_extracted_paths": len(extracted_paths)
        }

    except HTTPException:
        # Re-raise HTTP exceptions as-is
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to extract archive: {str(e)}"
        )
    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            os.unlink(temp_file_path)
        if staging_path and staging_path.exists():
            shutil.rmtree(staging_path, ignore_errors=True)
        if backup_holder and backup_holder.exists() and not backup_moved:
            shutil.rmtree(backup_holder, ignore_errors=True)


@app.delete("/{path:path}")
async def delete_path(
    path: str,
    _: None = Depends(verify_api_token)
):
    """Handle DELETE requests to remove files or directories under the base directory"""
    try:
        ensure_path_allowed(path)
        # Require a non-empty path to avoid deleting the entire base directory
        if not path.strip("/"):
            raise HTTPException(
                status_code=400,
                detail="Path is required for DELETE and cannot be the base directory"
            )

        # Resolve base and target paths for safety
        base_path = pathlib.Path(settings.base_directory).resolve()
        target_path = (base_path / path.lstrip('/')).resolve()

        # Ensure target path stays within the configured base directory
        if base_path != target_path and base_path not in target_path.parents:
            raise HTTPException(
                status_code=400,
                detail="Invalid path: must reside within the configured base directory"
            )

        # Validate base directory exists and is writable
        if not base_path.exists():
            raise HTTPException(
                status_code=500,
                detail=f"Base directory does not exist: {settings.base_directory}. Please ensure the directory is properly mounted and accessible."
            )

        if not os.access(base_path, os.W_OK):
            raise HTTPException(
                status_code=500,
                detail=f"Base directory is not writable: {settings.base_directory}. Please check directory permissions."
            )

        # Return 404 when the target does not exist
        if not target_path.exists():
            raise HTTPException(
                status_code=404,
                detail=f"Path not found: /{path}"
            )

        # Remove the target path (file or directory)
        deleted_type = "directory" if target_path.is_dir() else "file"

        if target_path.is_dir():
            shutil.rmtree(target_path)
        else:
            target_path.unlink()

        # Remove empty parent directories up to the base directory
        removed_parent_dirs = remove_empty_parent_directories(target_path, base_path)

        response_data = {
            "endpoint": f"/{path}",
            "method": "DELETE",
            "deleted_path": str(target_path),
            "status": "deleted",
            "deleted_type": deleted_type
        }
        
        # Include information about removed parent directories if any
        if removed_parent_dirs:
            response_data["removed_empty_parents"] = removed_parent_dirs
        
        return response_data

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to delete path: {str(e)}"
        )
