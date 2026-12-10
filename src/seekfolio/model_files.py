"""Install pinned model files without leaving a partially downloaded asset."""

import hashlib
import tempfile
from pathlib import Path
from urllib.request import urlopen


class ModelError(RuntimeError):
    """Local weights or inference could not be used."""


def verified_bytes(path: Path, size: int, sha256: str) -> bytes:
    with path.open("rb") as source:
        data = source.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != sha256:
        raise ModelError("模型文件未通过 SHA-256 校验，请重新安装。")
    return data


def install_model_file(destination: Path, url: str, size: int, sha256: str) -> None:
    if destination.is_file() and destination.stat().st_size == size:
        with destination.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() == sha256:
                return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, suffix=".part", delete=False
        ) as out:
            temporary = Path(out.name)
            with urlopen(url, timeout=30) as response:
                remaining = size
                digest = hashlib.sha256()
                while chunk := response.read(min(remaining + 1, 1024 * 1024)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ModelError("权重下载大小与预期不符。")
                    digest.update(chunk)
                    out.write(chunk)
                if remaining or digest.hexdigest() != sha256:
                    raise ModelError("权重下载未通过 SHA-256 校验。")
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
