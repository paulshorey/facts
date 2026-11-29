"""Private content-addressed delivery; provider storage is not object-locked."""

from __future__ import annotations

from concurrent.futures import CancelledError
from contextvars import ContextVar

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tempfile
import threading
from urllib.parse import urlsplit

from .errors import FactsError, FactsRuntimeError, ProjectError


# Larger objects use multipart uploads to bound memory and individual request size.
MULTIPART_THRESHOLD = 256 * 1024 * 1024
MULTIPART_PART_SIZE = 64 * 1024 * 1024
MULTIPART_MAX_PARTS = 10_000
KNOWN_CODES = frozenset(
    """AccessDenied BadDigest ConditionalRequestConflict EntityTooLarge EntityTooSmall InternalError
    InvalidAccessKeyId InvalidDigest InvalidPart InvalidPartOrder NoSuchBucket NoSuchUpload NotImplemented PreconditionFailed
    RequestTimeout RequestTimeTooSkewed ServiceUnavailable SignatureDoesNotMatch SlowDown""".split()
)
# Each multipart upload holds one part in memory, whatever the delivery worker count.
_multipart_slots = threading.BoundedSemaphore(2)


# Each delivery worker binds its own invocation's cancellation event.
delivery_stop = ContextVar("delivery_stop", default=None)


def check_delivery_stop():
    event = delivery_stop.get()
    if event is not None and event.is_set():
        raise CancelledError("Delivery interrupted")


class MissingObject(ProjectError, FileNotFoundError):
    def __init__(self, key):
        super().__init__("Artifact object is missing: " + str(key))


def safe_path(value):
    path = PurePosixPath(value)
    if not value or path.is_absolute() or any(p in {"", ".", ".."} for p in value.split("/")) or "\\" in value:
        raise FactsError("Unsafe artifact path")
    return path


def digest_file(path):
    digest = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class DirectoryStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.identity = "directory:" + str(self.root)

    def path(self, key):
        path = self.root / str(safe_path(key))
        if not path.resolve().is_relative_to(self.root) or any(
            p.is_symlink() for p in [path, *path.parents] if p != self.root
        ):
            raise FactsError("Artifact path escapes its store")
        return path

    def open(self, key):
        try:
            return self.path(key).open("rb")
        except FileNotFoundError:
            raise MissingObject(key) from None

    def put_file(self, key, source):
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                with Path(source).open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        check_delivery_stop()
                        output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
                try:
                    os.link(temporary, target)
                    return True
                except FileExistsError:
                    return False
            finally:
                temporary.unlink(missing_ok=True)

    def keys(self, prefix):
        folder = self.path(prefix)
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                key = path.relative_to(self.root).as_posix()
                self.path(key)
                yield key

    def replace_file(self, key, source):
        """Explicit repair only; ordinary delivery never calls this."""
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                with Path(source).open("rb") as original:
                    while chunk := original.read(1024 * 1024):
                        stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)


class S3Store:
    def __init__(self, environ=None):
        import boto3
        from botocore.config import Config

        env = os.environ if environ is None else environ
        names = ["FACTS_S3_ENDPOINT", "FACTS_S3_BUCKET", "FACTS_S3_ACCESS_KEY_ID", "FACTS_S3_SECRET_ACCESS_KEY"]
        if any(not env.get(k) for k in names):
            raise FactsError("Configure the four FACTS_S3 connection variables")
        endpoint = urlsplit(env["FACTS_S3_ENDPOINT"])
        if (
            endpoint.scheme != "https"
            or not endpoint.hostname
            or endpoint.username
            or endpoint.password
            or endpoint.query
            or endpoint.fragment
            or endpoint.path not in {"", "/"}
        ):
            raise FactsError("Artifact endpoint must be a credential-free HTTPS origin")
        self.bucket = env["FACTS_S3_BUCKET"]
        self.prefix = env.get("FACTS_S3_PREFIX", "facts-v1").strip("/")
        safe_path(self.prefix)
        self.identity = f"s3:{endpoint.netloc.lower()}/{self.bucket}/{self.prefix}"
        self.client = boto3.client(
            "s3",
            endpoint_url=env["FACTS_S3_ENDPOINT"],
            aws_access_key_id=env["FACTS_S3_ACCESS_KEY_ID"],
            aws_secret_access_key=env["FACTS_S3_SECRET_ACCESS_KEY"],
            region_name=env.get("FACTS_S3_REGION", "auto"),
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=20,
                read_timeout=180,
                max_pool_connections=32,
                retries={"max_attempts": 3},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def key(self, key):
        return self.prefix + "/" + str(safe_path(key))

    def open(self, key):
        from botocore.exceptions import ClientError

        try:
            return self.client.get_object(Bucket=self.bucket, Key=self.key(key))["Body"]
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {"NoSuchKey", "404", "NotFound"}:
                raise MissingObject(key) from None
            raise FactsRuntimeError("Artifact download failed") from None

    def put_file(self, key, source):
        """Create a key only if absent, as far as the provider enforces If-None-Match."""
        return self._upload(key, source, {"IfNoneMatch": "*"})

    def _upload(self, key, source, condition):
        from botocore.exceptions import ClientError

        check_delivery_stop()
        size = Path(source).stat().st_size
        try:
            with Path(source).open("rb") as body:
                if size <= MULTIPART_THRESHOLD:
                    self.client.put_object(Bucket=self.bucket, Key=self.key(key), Body=body, **condition)
                else:
                    with _multipart_slots:
                        self._multipart(key, body, size, condition)
            return True
        except ClientError as error:
            code = str(error.response.get("Error", {}).get("Code"))
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            # Only the requests that carry the condition can report that the key exists.
            if (
                condition
                and error.operation_name in {"PutObject", "CompleteMultipartUpload"}
                and (status == 412 or code in {"PreconditionFailed", "412"})
            ):
                return False
            # The provider writes the code: show it only when it is one of the known names, never its message.
            if code not in KNOWN_CODES:
                code = "unrecognized code"
            raise FactsRuntimeError(f"Artifact upload failed ({code}): {key}") from None

    def _multipart(self, key, body, size, condition):
        """Sequential parts with per-part MD5; the caller re-reads and hashes the result."""
        target = {"Bucket": self.bucket, "Key": self.key(key)}
        part_size = max(MULTIPART_PART_SIZE, -(-size // MULTIPART_MAX_PARTS))
        check_delivery_stop()
        upload = self.client.create_multipart_upload(**target)["UploadId"]
        try:
            # A hard kill cannot run cleanup. Identify this exact upload even if
            # another process is uploading the same content-addressed object.
            sys.stderr.write(json.dumps({"multipart_key": key, "upload_id": upload}) + "\n")
            sys.stderr.flush()
            parts = []
            while chunk := body.read(part_size):
                check_delivery_stop()
                number = len(parts) + 1
                checksum = base64.b64encode(hashlib.md5(chunk).digest()).decode()
                etag = self.client.upload_part(
                    **target, UploadId=upload, PartNumber=number, Body=chunk, ContentMD5=checksum
                )["ETag"]
                parts.append({"PartNumber": number, "ETag": etag})
            # The condition is evaluated when the object is assembled, not when parts start.
            check_delivery_stop()
            self.client.complete_multipart_upload(
                **target, UploadId=upload, MultipartUpload={"Parts": parts}, **condition
            )
        except BaseException:
            # Leave no billed, invisible parts behind; the original failure is what matters.
            try:
                self.client.abort_multipart_upload(**target, UploadId=upload)
            except Exception:
                print(
                    f"Could not abort the multipart upload for {key}. Check upload ID {json.dumps(upload)}.",
                    file=sys.stderr,
                    flush=True,
                )
            raise

    def keys(self, prefix):
        start = self.key(prefix) + "/"
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=start):
            for item in page.get("Contents", []):
                if not item["Key"].startswith(start):
                    raise FactsError("Unexpected listing prefix")
                key = item["Key"][len(self.prefix) + 1 :]
                safe_path(key)
                yield key

    def replace_file(self, key, source):
        """Explicit repair only, after quarantine; no provider CAS is claimed."""
        self._upload(key, source, {})


def verify_object(store, key, digest, size):
    check_delivery_stop()
    calculated = hashlib.sha256()
    length = 0
    with store.open(key) as stream:
        while chunk := stream.read(1024 * 1024):
            check_delivery_stop()
            calculated.update(chunk)
            length += len(chunk)
    if length != size or calculated.hexdigest() != digest:
        raise FactsError("Artifact bytes do not match their manifest: " + key)


def ensure_object(store, key, source, digest, size):
    try:
        verify_object(store, key, digest, size)
        return False
    except MissingObject:
        uploaded = store.put_file(key, source)
        verify_object(store, key, digest, size)
        return uploaded
