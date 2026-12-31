#!/usr/bin/env python3
"""Amazon S3 ObjectStore + AWS Secrets Manager loader (skill script)."""
from __future__ import annotations

import argparse
import base64
import io
import json
import logging
import mimetypes
import sys
import time
from pathlib import Path

SCHEME = "s3"
PART_SIZE = 8 * 1024 * 1024
logger = logging.getLogger("aws_storage")


def _boto3():
    import boto3  # lazy: importing this module must not require boto3
    return boto3


def parse_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("s3://"):
        raise ValueError(f"Not an s3:// URI: {uri}")
    bucket, _, key = uri[5:].partition("/")
    return bucket, key


class _ResumableS3Reader(io.RawIOBase):
    """Read an S3 object sequentially; resume from the current offset on a dropped stream."""

    RETRIES = 5

    def __init__(self, s3, bucket: str, key: str):
        self._s3, self._bucket, self._key = s3, bucket, key
        self._pos, self._body, self._eof = 0, None, False

    def readable(self) -> bool:
        return True

    def _open(self):
        extra = {"Range": f"bytes={self._pos}-"} if self._pos else {}
        self._body = self._s3.get_object(Bucket=self._bucket, Key=self._key, **extra)["Body"]

    def read(self, size: int = -1) -> bytes:
        if self._eof:
            return b""
        for attempt in range(self.RETRIES + 1):
            try:
                if self._body is None:
                    self._open()
                data = self._body.read(None if size is None or size < 0 else size)
                break
            except Exception as error:  # botocore read timeouts / IncompleteRead / connection resets
                self._discard()
                if attempt == self.RETRIES:
                    raise
                logger.warning("S3 read interrupted key=%s offset=%d error_type=%s; resuming",
                               self._key, self._pos, type(error).__name__)
                time.sleep(min(2 ** attempt, 10))
        if not data and size != 0:
            self._eof = True
        self._pos += len(data)
        return data

    def readinto(self, buffer) -> int:
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def _discard(self):
        if self._body is not None:
            try:
                self._body.close()
            except Exception:
                pass
        self._body = None

    def close(self):
        self._discard()
        super().close()


class S3Store:
    scheme = SCHEME

    def __init__(self, bucket: str, client=None, region: str | None = None):
        self.bucket = bucket
        self.s3 = client or _boto3().client("s3", region_name=region)

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"

    def exists(self, key: str) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception as error:
            code = str(getattr(error, "response", {}).get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def size(self, key: str) -> int:
        return int(self.s3.head_object(Bucket=self.bucket, Key=key)["ContentLength"])

    def modified(self, key: str) -> float:
        return self.s3.head_object(Bucket=self.bucket, Key=key)["LastModified"].timestamp()

    def list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            keys.extend(obj["Key"] for obj in page.get("Contents", []))
        return keys

    def download(self, key: str, path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.s3.download_file(self.bucket, key, str(path))

    def open_read(self, key: str):
        """Sequential binary reader; reconnects with a byte Range if the stream drops."""
        return _ResumableS3Reader(self.s3, self.bucket, key)

    @staticmethod
    def _extra(content_type: str, metadata: dict | None) -> dict:
        extra = {"ContentType": content_type}
        if metadata:
            extra["Metadata"] = {str(k): str(v) for k, v in metadata.items()}
        return extra

    def upload(self, path, key: str, content_type: str, metadata: dict | None = None) -> str:
        self.s3.upload_file(str(path), self.bucket, key, ExtraArgs=self._extra(content_type, metadata))
        return self.uri(key)

    def upload_stream(self, fileobj, key: str, content_type: str, metadata: dict | None = None) -> str:
        # Never pass a non-seekable Atlas response to boto3's transfer manager.
        # A part is at most 8 MiB and can be retried by the S3 SDK.
        extra = self._extra(content_type, metadata)
        target = self.uri(key)
        started = time.monotonic()
        stage, sent, upload_id = "read_first_part", 0, None
        logger.info("S3 upload starting target=%s part_size=%d", target, PART_SIZE)

        def read_part():
            data = bytearray()
            while len(data) < PART_SIZE:
                chunk = fileobj.read(PART_SIZE - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            return bytes(data)

        try:
            first = read_part()
            if len(first) < PART_SIZE:
                stage = "put_object"
                self.s3.put_object(Bucket=self.bucket, Key=key, Body=first, **extra)
                sent = len(first)
            else:
                stage = "create_multipart_upload"
                upload_id = self.s3.create_multipart_upload(Bucket=self.bucket, Key=key, **extra)["UploadId"]
                parts = []
                part = first
                while part:
                    number = len(parts) + 1
                    stage = "upload_part"
                    result = self.s3.upload_part(Bucket=self.bucket, Key=key, UploadId=upload_id,
                                                 PartNumber=number, Body=part)
                    parts.append({"PartNumber": number, "ETag": result["ETag"]})
                    sent += len(part)
                    stage = "read_next_part"
                    part = read_part()
                stage = "complete_multipart_upload"
                self.s3.complete_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id,
                                                   MultipartUpload={"Parts": parts})
            logger.info("S3 upload complete target=%s bytes_confirmed=%d elapsed_seconds=%.1f",
                        target, sent, time.monotonic() - started)
        except BaseException as error:
            response = getattr(error, "response", {})
            response = response if isinstance(response, dict) else {}
            detail = response.get("Error", {})
            detail = detail if isinstance(detail, dict) else {}
            meta = response.get("ResponseMetadata", {})
            meta = meta if isinstance(meta, dict) else {}
            logger.error("S3 upload failed target=%s phase=%s bytes_confirmed=%d "
                         "elapsed_seconds=%.1f error_type=%s aws_code=%s aws_message=%s "
                         "http_status=%s request_id=%s",
                         target, stage, sent, time.monotonic() - started, type(error).__name__,
                         detail.get("Code"), str(detail.get("Message", "")).replace("\n", " ")[:300],
                         meta.get("HTTPStatusCode"), meta.get("RequestId"))
            if upload_id is not None:
                try:
                    self.s3.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id)
                except Exception as abort_error:
                    logger.warning("S3 multipart abort failed target=%s error_type=%s",
                                   target, type(abort_error).__name__)
            raise
        return target

    def put_text(self, key: str, text: str, content_type: str) -> str:
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=text.encode("utf-8"), ContentType=content_type)
        return self.uri(key)

    def get_text(self, key: str) -> str:
        return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read().decode("utf-8")


def load_secret(secret_id: str, client=None, region: str | None = None) -> dict:
    client = client or _boto3().client("secretsmanager", region_name=region)
    value = client.get_secret_value(SecretId=secret_id)
    if value.get("SecretString"):
        raw = value["SecretString"]
    else:
        blob = value["SecretBinary"]
        if isinstance(blob, str):
            blob = base64.b64decode(blob)
        raw = blob.decode("utf-8")
    return json.loads(raw)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ls").add_argument("uri")
    cp = sub.add_parser("cp"); cp.add_argument("src"); cp.add_argument("dst")
    sub.add_parser("exists").add_argument("uri")
    sub.add_parser("secret-keys").add_argument("secret_id")
    args = p.parse_args(argv)
    if args.cmd == "ls":
        bucket, prefix = parse_uri(args.uri)
        print("\n".join(S3Store(bucket).list_keys(prefix)))
    elif args.cmd == "cp":
        if args.src.startswith("s3://"):
            bucket, key = parse_uri(args.src); S3Store(bucket).download(key, args.dst)
        else:
            bucket, key = parse_uri(args.dst)
            ctype = mimetypes.guess_type(args.src)[0] or "application/octet-stream"
            print(S3Store(bucket).upload(args.src, key, ctype))
    elif args.cmd == "exists":
        bucket, key = parse_uri(args.uri)
        ok = S3Store(bucket).exists(key); print(json.dumps(ok)); return 0 if ok else 1
    elif args.cmd == "secret-keys":
        print(json.dumps(sorted(load_secret(args.secret_id)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
