"""MinIO là kho object. API chỉ ký URL; trình duyệt tải thẳng lên bucket."""

import base64
import hashlib
import io
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any

from app.accounts import PlatformError
from app.config import (
    MINIO_ACCESS_KEY,
    MINIO_BUCKET,
    MINIO_ENDPOINT,
    MINIO_PUBLIC_ENDPOINT,
    MINIO_SECRET_KEY,
    MINIO_SECURE,
)

_internal: Any = None
_public: Any = None


def _connect(endpoint: str, ensure: bool) -> Any:
    from minio import Minio

    client = Minio(
        endpoint,
        access_key=MINIO_ACCESS_KEY,
        secret_key=MINIO_SECRET_KEY,
        secure=MINIO_SECURE,
        region="us-east-1",
    )
    if ensure and not client.bucket_exists(MINIO_BUCKET):
        client.make_bucket(MINIO_BUCKET)
    return client


def internal() -> Any:
    global _internal
    if _internal is None:
        try:
            _internal = _connect(MINIO_ENDPOINT, ensure=True)
        except Exception as exc:
            raise PlatformError(503, "Kho object chưa sẵn sàng.") from exc
    return _internal


def public() -> Any:
    global _public
    if _public is None:
        try:
            _public = _connect(MINIO_PUBLIC_ENDPOINT, ensure=False)
        except Exception as exc:
            raise PlatformError(503, "Kho object chưa sẵn sàng.") from exc
    return _public


def ensure_bucket() -> None:
    client = internal()
    payload = (
        "<CORSConfiguration><CORSRule>"
        "<AllowedOrigin>*</AllowedOrigin>"
        "<AllowedMethod>GET</AllowedMethod>"
        "<AllowedMethod>PUT</AllowedMethod>"
        "<AllowedMethod>HEAD</AllowedMethod>"
        "<AllowedHeader>*</AllowedHeader>"
        "<ExposeHeader>ETag</ExposeHeader>"
        "<MaxAgeSeconds>3000</MaxAgeSeconds>"
        "</CORSRule></CORSConfiguration>"
    ).encode()
    digest = base64.b64encode(hashlib.md5(payload).digest()).decode()
    try:
        client._execute(
            "PUT",
            MINIO_BUCKET,
            body=payload,
            headers={"Content-MD5": digest},
            query_params={"cors": ""},
        )
    except Exception as exc:
        if "NotImplemented" not in str(exc):
            raise


def presign_put(object_key: str) -> str:
    return public().presigned_put_object(MINIO_BUCKET, object_key, expires=timedelta(minutes=15))


def presign_get(object_key: str) -> str:
    return public().presigned_get_object(MINIO_BUCKET, object_key, expires=timedelta(minutes=15))


def put_bytes(object_key: str, payload: bytes, content_type: str) -> None:
    try:
        internal().put_object(
            MINIO_BUCKET,
            object_key,
            io.BytesIO(payload),
            length=len(payload),
            content_type=content_type or "application/octet-stream",
        )
    except PlatformError:
        raise
    except Exception as exc:
        raise PlatformError(503, "Không ghi được file vào kho object.") from exc


def stat_and_hash(object_key: str) -> tuple[int, str]:
    try:
        info = internal().stat_object(MINIO_BUCKET, object_key)
        response = internal().get_object(MINIO_BUCKET, object_key)
    except PlatformError:
        raise
    except Exception as exc:
        raise PlatformError(400, "Chưa thấy file trên kho object.") from exc
    hasher = hashlib.sha256()
    try:
        for chunk in response.stream(1024 * 1024):
            hasher.update(chunk)
    finally:
        response.close()
        response.release_conn()
    return int(info.size or 0), hasher.hexdigest()


def exists(object_key: str) -> bool:
    try:
        internal().stat_object(MINIO_BUCKET, object_key)
        return True
    except Exception:
        return False


def remove(object_key: str) -> None:
    try:
        internal().remove_object(MINIO_BUCKET, object_key)
    except Exception:
        return


def download(object_key: str, suffix: str) -> str:
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix or ".bin")
    path = handle.name
    handle.close()
    try:
        internal().fget_object(MINIO_BUCKET, object_key, path)
    except Exception as exc:
        Path(path).unlink(missing_ok=True)
        raise FileNotFoundError("Không tải được object để xử lý.") from exc
    return path
