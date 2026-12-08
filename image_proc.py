"""图片处理：算 sha256 / pHash，生成可重发的缩略图。"""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
from PIL import Image

# 长边 1080：手机长截图在 512 下缩到 237px 宽，正文小字不可读；
# 实测 1170x2532 的截图 512→2472B / 1080→4862B，多这 2.4KB 换来可读性，值得。
THUMB_MAX = 1080
THUMB_QUALITY = 80


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dct_matrix(n: int) -> np.ndarray:
    k = np.arange(n).reshape(-1, 1)
    x = np.arange(n).reshape(1, -1)
    return np.cos(np.pi * (2 * x + 1) * k / (2 * n)) * np.sqrt(2.0 / n)


def phash_of(image: Image.Image, hash_size: int = 8) -> int:
    """DCT 感知哈希（64bit）；重压缩/缩放后汉明距离仍接近 0。"""
    gray = image.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    arr = np.asarray(gray, dtype=np.float64)
    mat = _dct_matrix(arr.shape[0])
    dct = mat @ arr @ mat.T
    low = dct[:hash_size, :hash_size]
    flat = low.flatten()
    med = np.median(flat[1:]) if flat.size > 1 else 0.0
    value = 0
    for bit in flat > med:
        value = (value << 1) | int(bit)
    return value


def hamming(a: int, b: int) -> int:
    return bin(int(a) ^ int(b)).count("1")


def make_thumbnail(image: Image.Image) -> Tuple[bytes, int, int]:
    """长边缩到 512 的 WebP；返回 (字节, 宽, 高)。"""
    copy = image.copy()
    copy.thumbnail((THUMB_MAX, THUMB_MAX), Image.Resampling.LANCZOS)
    if copy.mode not in ("RGB", "RGBA"):
        copy = copy.convert("RGB")
    buf = io.BytesIO()
    copy.save(buf, format="WEBP", quality=THUMB_QUALITY)
    return buf.getvalue(), copy.width, copy.height


def process_image(data: bytes, thumbs_dir: Path) -> Optional[dict]:
    """把原始字节处理成可入库的描述；失败返回 None（调用方记 unrecoverable）。"""
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception:
        return None

    digest = sha256_of(data)
    try:
        phash = phash_of(image)
        thumb_bytes, width, height = make_thumbnail(image)
    except Exception:
        return None

    sub = thumbs_dir / digest[:2] / digest[2:4]
    sub.mkdir(parents=True, exist_ok=True)
    thumb_path = sub / (digest + ".webp")
    if not thumb_path.exists():
        thumb_path.write_bytes(thumb_bytes)

    return {
        "sha256": digest,
        "phash": phash,
        "thumb_path": str(thumb_path),
        "bytes": len(thumb_bytes),
        "width": width,
        "height": height,
        "mime": "image/webp",
        "orig_bytes": len(data),
        "orig_width": image.width,
        "orig_height": image.height,
    }


def delete_thumb(thumb_path: str) -> bool:
    """删除缩略图；用于清理孤儿资源。"""
    try:
        path = Path(thumb_path)
        if path.is_file():
            path.unlink()
            return True
    except OSError:
        pass
    return False
