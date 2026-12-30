"""OCI Object Storage with signed requests and no vendor SDK: create-only upload and reads."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.utils import formatdate
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_REGION = re.compile(r"[a-z]+-[a-z]+-[0-9]+")


class UploadError(RuntimeError):
    """The provider did not confirm the upload. The message holds no identifiers."""


@dataclass
class Uploader:
    region: str
    namespace: str
    key_id: str  # tenancy/user/fingerprint
    private_key_pem: bytes
    timeout: float = 600.0

    def __post_init__(self) -> None:
        if not _REGION.fullmatch(self.region) or not _LABEL.fullmatch(self.namespace):
            raise ValueError("bad region or namespace")
        self._key = serialization.load_pem_private_key(self.private_key_pem, password=None)

    def _signed(self, method: str, path: str) -> tuple[str, dict[str, str]]:
        """URL and headers of a request signed over date, request target and host."""
        host = f"objectstorage.{self.region}.oraclecloud.com"
        date = formatdate(usegmt=True)
        signing = f"date: {date}\n(request-target): {method} {path}\nhost: {host}"
        signature = self._key.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256())
        authorization = (
            f'Signature version="1",keyId="{self.key_id}",algorithm="rsa-sha256",'
            'headers="date (request-target) host",'
            f'signature="{base64.b64encode(signature).decode()}"'
        )
        return f"https://{host}{path}", {"date": date, "authorization": authorization}

    def _bucket(self, bucket: str) -> str:
        if not _LABEL.fullmatch(bucket):
            raise ValueError("bad bucket name")
        return f"/n/{self.namespace}/b/{bucket}/o"

    def request(self, bucket: str, name: str, body: bytes) -> urllib.request.Request:
        if not _LABEL.fullmatch(name):
            raise ValueError("bad object name")
        url, headers = self._signed("put", f"{self._bucket(bucket)}/{name}")
        headers |= {
            "content-type": "application/octet-stream",
            # The service rejects a body that does not match, and never replaces an object.
            "content-md5": base64.b64encode(hashlib.md5(body).digest()).decode(),
            "if-none-match": "*",
        }
        return urllib.request.Request(url, data=body, headers=headers, method="PUT")

    def put(self, bucket: str, name: str, body: bytes) -> None:
        request = self.request(bucket, name, body)
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            confirmed = response.headers.get("opc-content-md5")
            if response.status != 200 or confirmed != request.get_header("Content-md5"):
                raise UploadError("upload not confirmed")

    def _read(self, path: str, limit: int) -> bytes:
        url, headers = self._signed("get", path)
        request = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("response larger than expected")
        return data

    def list(self, bucket: str) -> list[dict[str, Any]]:
        """Every object of the bucket as {name, size, timeCreated}."""
        found: list[dict[str, Any]] = []
        start = ""
        while True:
            query = "?fields=name%2Csize%2CtimeCreated&limit=1000" + (
                f"&start={start}" if start else ""
            )
            page = json.loads(self._read(self._bucket(bucket) + query, 5_000_000))
            found += page["objects"]
            if not page.get("nextStartWith"):
                return found
            start = urllib.parse.quote(page["nextStartWith"], safe="")

    def get(self, bucket: str, name: str, size: int) -> bytes:
        quoted = urllib.parse.quote(name, safe="")
        return self._read(f"{self._bucket(bucket)}/{quoted}", size)
