"""S3-compatible object storage. PDFs live in the bucket; the DB keeps only the key."""
from functools import lru_cache
from app.core.config import get_settings
from app.core.logging import log_service


@lru_cache
def _client(public: bool = False):
    import boto3
    from botocore.config import Config
    s = get_settings()
    endpoint = (s.S3_PUBLIC_ENDPOINT_URL or s.S3_ENDPOINT_URL) if public else s.S3_ENDPOINT_URL
    return boto3.client("s3", endpoint_url=endpoint or None, aws_access_key_id=s.S3_ACCESS_KEY or None,
                        aws_secret_access_key=s.S3_SECRET_KEY or None, region_name=s.S3_REGION,
                        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}))


def enabled() -> bool:
    return bool(get_settings().S3_ENDPOINT_URL or get_settings().S3_ACCESS_KEY)


@log_service("chatgst.services.storage")
def signed_pdf_url(key: str | None) -> str | None:
    if not key or not enabled():
        return None
    s = get_settings()
    return _client(public=True).generate_presigned_url("get_object", Params={"Bucket": s.S3_BUCKET, "Key": key},
                                            ExpiresIn=s.PRESIGN_SECONDS)


@log_service("chatgst.services.storage")
def upload_file(path: str, key: str, content_type: str = "application/pdf") -> None:
    _client().upload_file(path, get_settings().S3_BUCKET, key, ExtraArgs={"ContentType": content_type})


@log_service("chatgst.services.storage")
def exists(key: str) -> bool:
    from botocore.exceptions import ClientError
    try:
        _client().head_object(Bucket=get_settings().S3_BUCKET, Key=key)
        return True
    except ClientError:
        return False


@log_service("chatgst.services.storage")
def ensure_bucket() -> None:
    from botocore.exceptions import ClientError
    b = get_settings().S3_BUCKET
    try:
        _client().head_bucket(Bucket=b)
    except ClientError:
        _client().create_bucket(Bucket=b)
