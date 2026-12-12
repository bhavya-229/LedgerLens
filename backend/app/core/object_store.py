"""S3-compatible (MinIO) and local object store abstractions for statement PDFs."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import shutil
import tempfile
from typing import BinaryIO, Optional

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from app.config import settings
from app.errors import ErrorCode, ProcessingError


@dataclass
class StoredObjectMetadata:
    """Metadata produced after streaming a PDF upload to object storage."""

    object_key: str
    sha256: str
    size_bytes: int
    sample_bytes: bytes


def _spool_hash_and_sample(
    file_stream: BinaryIO,
    max_mb: int,
    sample_limit: int = 65536,
) -> tuple[tempfile.SpooledTemporaryFile, str, int, bytes]:
    """Read stream once to compute SHA-256, enforce size bounds, and capture header sample."""
    max_bytes = max_mb * 1024 * 1024
    spool = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024)
    hasher = hashlib.sha256()
    size_bytes = 0
    sample_chunks: list[bytes] = []
    sample_len = 0

    try:
        file_stream.seek(0)
    except Exception:
        pass

    try:
        while chunk := file_stream.read(65536):
            size_bytes += len(chunk)
            if size_bytes > max_bytes:
                spool.close()
                raise ProcessingError(
                    code=ErrorCode.FILE_TOO_LARGE,
                    message=f"File size exceeds maximum allowed limit ({max_mb} MB).",
                    details={"size_bytes": size_bytes, "max_bytes": max_bytes},
                )
            hasher.update(chunk)
            if sample_len < sample_limit:
                take = chunk[: sample_limit - sample_len]
                sample_chunks.append(take)
                sample_len += len(take)
            spool.write(chunk)

        if size_bytes == 0:
            spool.close()
            raise ProcessingError(
                code=ErrorCode.FILE_EMPTY,
                message="Uploaded file is empty (0 bytes).",
            )

        spool.seek(0)
        return spool, hasher.hexdigest(), size_bytes, b"".join(sample_chunks)
    except ProcessingError:
        raise
    except Exception as exc:
        spool.close()
        raise ProcessingError(
            code=ErrorCode.STORAGE_ERROR,
            message=f"Failed reading upload stream: {exc}",
            status_code=500,
        )


class S3ObjectStore:
    """MinIO / S3-compatible object store backed by boto3."""

    def __init__(
        self,
        endpoint_url: Optional[str] = None,
        access_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        bucket: Optional[str] = None,
        region: Optional[str] = None,
    ):
        self.endpoint_url = endpoint_url or settings.S3_ENDPOINT_URL
        self.access_key = access_key or settings.S3_ACCESS_KEY
        self.secret_key = secret_key or settings.S3_SECRET_KEY
        self.bucket = bucket or settings.S3_BUCKET
        self.region = region or settings.S3_REGION
        self._bucket_ready = False
        self._client = boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            aws_access_key_id=self.access_key,
            aws_secret_access_key=self.secret_key,
            region_name=self.region,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=3,
                read_timeout=15,
                retries={"max_attempts": 2},
            ),
        )

    def ensure_bucket(self) -> None:
        """Create the target S3 bucket idempotently once per process."""
        if self._bucket_ready:
            return
        try:
            self._client.head_bucket(Bucket=self.bucket)
            self._bucket_ready = True
        except ClientError:
            try:
                self._client.create_bucket(Bucket=self.bucket)
            except ClientError as create_err:
                code = create_err.response.get("Error", {}).get("Code", "")
                if code not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                    raise
            self._bucket_ready = True

    def upload_stream(
        self, file_stream: BinaryIO, object_key: str, max_mb: int = settings.MAX_UPLOAD_MB
    ) -> StoredObjectMetadata:
        """Stream upload directly to MinIO while computing SHA-256 in a single pass."""
        spool, sha256, size_bytes, sample_bytes = _spool_hash_and_sample(file_stream, max_mb=max_mb)
        try:
            self.ensure_bucket()
            self._client.put_object(
                Bucket=self.bucket,
                Key=object_key,
                Body=spool,
                ContentLength=size_bytes,
                ContentType="application/pdf",
                Metadata={"sha256": sha256},
            )
            return StoredObjectMetadata(
                object_key=object_key,
                sha256=sha256,
                size_bytes=size_bytes,
                sample_bytes=sample_bytes,
            )
        except ProcessingError:
            raise
        except Exception as exc:
            raise ProcessingError(
                code=ErrorCode.STORAGE_ERROR,
                message=f"Object storage upload failed: {exc}",
                status_code=503,
            )
        finally:
            spool.close()

    def download_to_path(self, object_key: str, dest_path: Path) -> None:
        """Download object from MinIO to a local worker file path."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._client.download_file(self.bucket, object_key, str(dest_path))
        except Exception as exc:
            raise ProcessingError(
                code=ErrorCode.STORAGE_ERROR,
                message=f"Failed to download PDF from MinIO ({object_key}): {exc}",
                status_code=503,
            )

    def delete_object(self, object_key: str) -> None:
        """Delete an object from MinIO."""
        try:
            self._client.delete_object(Bucket=self.bucket, Key=object_key)
        except Exception:
            pass


class LocalObjectStore:
    """Filesystem fallback object store used in local unit tests without MinIO."""

    def __init__(self, root_dir: Optional[Path] = None):
        self.root_dir = root_dir or (settings.DATA_DIR / "objects")
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def ensure_bucket(self) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def upload_stream(
        self, file_stream: BinaryIO, object_key: str, max_mb: int = settings.MAX_UPLOAD_MB
    ) -> StoredObjectMetadata:
        spool, sha256, size_bytes, sample_bytes = _spool_hash_and_sample(file_stream, max_mb=max_mb)
        target = self.root_dir / object_key
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(target, "wb") as f_out:
                shutil.copyfileobj(spool, f_out)
            return StoredObjectMetadata(
                object_key=object_key,
                sha256=sha256,
                size_bytes=size_bytes,
                sample_bytes=sample_bytes,
            )
        finally:
            spool.close()

    def download_to_path(self, object_key: str, dest_path: Path) -> None:
        src = self.root_dir / object_key
        if not src.exists():
            raise ProcessingError(
                code=ErrorCode.STORAGE_ERROR,
                message=f"Object not found in local object store: {object_key}",
                status_code=503,
            )
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest_path)

    def delete_object(self, object_key: str) -> None:
        target = self.root_dir / object_key
        try:
            if target.exists():
                target.unlink()
        except Exception:
            pass


def create_object_store():
    """Construct the configured object store backend."""
    if settings.OBJECT_STORE_MODE.lower() == "local":
        return LocalObjectStore()
    return S3ObjectStore()


object_store = create_object_store()
