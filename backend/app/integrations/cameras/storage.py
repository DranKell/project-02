"""Camera snapshot storage abstraction: a local volume for development and S3-compatible storage for production."""
import hashlib
import os
from abc import ABC, abstractmethod

from app.core.config import get_settings


class SnapshotStorage(ABC):
    @abstractmethod
    async def put(self, key: str, data: bytes, content_type: str) -> dict:
        """Store data under key. Return {object_key, size_bytes, checksum}."""

    @abstractmethod
    async def get(self, key: str) -> bytes | None:
        """Return stored bytes or None when the object does not exist."""


class LocalSnapshotStorage(SnapshotStorage):
    def __init__(self, base_dir: str):
        self.base_dir = os.path.abspath(base_dir)
        os.makedirs(self.base_dir, exist_ok=True)

    def _path(self, key: str) -> str:
        safe = key.replace("\\", "/").lstrip("/").replace("..", "_")
        path = os.path.abspath(os.path.join(self.base_dir, safe))
        if not path.startswith(self.base_dir):
            raise ValueError("invalid snapshot key")
        return path

    async def put(self, key: str, data: bytes, content_type: str) -> dict:
        path = self._path(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return {"object_key": key, "size_bytes": len(data), "checksum": hashlib.sha256(data).hexdigest()}

    async def get(self, key: str) -> bytes | None:
        path = self._path(key)
        if not os.path.exists(path):
            return None
        with open(path, "rb") as fh:
            return fh.read()


class S3SnapshotStorage(SnapshotStorage):
    """S3-compatible storage. Uses a minimal AWS Signature V4 signer (no extra dependency)."""

    def __init__(self, endpoint: str, bucket: str, access_key: str, secret_key: str, region: str = "us-east-1"):
        self.endpoint = endpoint.rstrip("/")
        self.bucket = bucket
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region

    def _sign(self, method: str, url: str, payload: bytes, headers: dict) -> dict:
        import hashlib
        import hmac
        from datetime import datetime, timezone
        from urllib.parse import urlparse
        u = urlparse(url)
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        datestamp = now.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(payload).hexdigest()
        headers = {**headers, "host": u.netloc, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
        signed = ";".join(sorted(k.lower() for k in headers))
        canon_headers = "".join(f"{k.lower()}:{str(headers[k]).strip()}\n" for k in sorted(headers, key=lambda x: x.lower()))
        canonical = f"{method}\n{u.path}\n\n{canon_headers}\n{signed}\n{payload_hash}"
        scope = f"{datestamp}/{self.region}/s3/aws4_request"
        string_to_sign = "AWS4-HMAC-SHA256\n" + amz_date + "\n" + scope + "\n" + hashlib.sha256(canonical.encode()).hexdigest()
        k_date = hmac.new(("AWS4" + self.secret_key).encode(), datestamp.encode(), hashlib.sha256).digest()
        k_region = hmac.new(k_date, self.region.encode(), hashlib.sha256).digest()
        k_service = hmac.new(k_region, b"s3", hashlib.sha256).digest()
        k_signing = hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()
        signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()
        headers["Authorization"] = f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, SignedHeaders={signed}, Signature={signature}"
        return headers

    async def put(self, key: str, data: bytes, content_type: str) -> dict:
        import hashlib
        import httpx
        url = f"{self.endpoint}/{self.bucket}/{key.lstrip('/')}"
        headers = self._sign("PUT", url, data, {"content-type": content_type})
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.put(url, content=data, headers=headers)
            r.raise_for_status()
        return {"object_key": key, "size_bytes": len(data), "checksum": hashlib.sha256(data).hexdigest()}

    async def get(self, key: str) -> bytes | None:
        import httpx
        url = f"{self.endpoint}/{self.bucket}/{key.lstrip('/')}"
        headers = self._sign("GET", url, b"", {})
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(url, headers=headers)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.content


def get_snapshot_storage() -> SnapshotStorage:
    s = get_settings()
    if s.SNAPSHOT_STORAGE == "s3" and s.S3_ENDPOINT_URL and s.S3_BUCKET:
        return S3SnapshotStorage(s.S3_ENDPOINT_URL, s.S3_BUCKET, s.S3_ACCESS_KEY, s.S3_SECRET_KEY, s.S3_REGION)
    return LocalSnapshotStorage(s.SNAPSHOT_LOCAL_DIR)
