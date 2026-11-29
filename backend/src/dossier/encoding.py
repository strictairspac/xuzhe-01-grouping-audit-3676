import json
from hashlib import sha256
from time import time_ns
from uuid import uuid4


def canonical(value) -> str:
    """确定性 JSON：键排序、紧凑分隔，保证同内容同哈希。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def content_hash(records) -> str:
    """一卷记录内容的规范化 SHA-256，用作内容指纹与换内容拒收依据。"""
    return sha256(canonical(records).encode("utf-8")).hexdigest()


def now_ms() -> int:
    return time_ns() // 1_000_000


def new_id() -> str:
    return str(uuid4())
