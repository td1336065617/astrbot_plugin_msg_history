"""图片处理用例：sha256 稳定、pHash 可去重、缩略图省空间。"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import image_proc


def _png(color, size=(300, 300), noise=True, fmt="PNG", quality=90) -> bytes:
    img = Image.new("RGB", size, color)
    if noise:
        rng = np.random.default_rng(7)
        arr = np.asarray(img).copy()
        arr[:80, :80] = rng.integers(0, 255, (80, 80, 3))
        img = Image.fromarray(arr)
    buf = io.BytesIO()
    img.save(buf, format=fmt, **({"quality": quality} if fmt == "JPEG" else {}))
    return buf.getvalue()


def test_sha256_is_stable_and_dedups(tmp_path):
    data = _png((10, 20, 30))
    assert image_proc.sha256_of(data) == image_proc.sha256_of(data)
    assert image_proc.sha256_of(data) != image_proc.sha256_of(_png((200, 20, 30)))


def test_phash_survives_recompression(tmp_path):
    original = _png((30, 60, 90), size=(400, 400))
    a = Image.open(io.BytesIO(original))
    recompressed = Image.open(io.BytesIO(_png((30, 60, 90), size=(400, 400), fmt="JPEG", quality=60)))

    dist = image_proc.hamming(image_proc.phash_of(a), image_proc.phash_of(recompressed))

    assert dist <= 10, "重压缩后仍应判为同一张，实测 %d" % dist


def _blocks(seed, size=(300, 300)) -> bytes:
    # pHash 的固有局限：大色块/规律纹理降采样后趋同，区分度用例要用无序内容
    rng = np.random.default_rng(seed)
    grid = rng.integers(0, 255, (6, 6, 3), dtype=np.uint8)
    img = Image.fromarray(grid).resize(size, Image.Resampling.NEAREST)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_phash_separates_different_images(tmp_path):
    a = Image.open(io.BytesIO(_blocks(1)))
    b = Image.open(io.BytesIO(_blocks(2)))

    distance = image_proc.hamming(image_proc.phash_of(a), image_proc.phash_of(b))
    assert distance > 10, "无关图必须能被区分，实测 %d" % distance



def test_thumbnail_shrinks_and_keeps_aspect(tmp_path):
    big = _png((80, 120, 160), size=(2000, 1000))
    info = image_proc.process_image(big, tmp_path / "thumbs")

    # 两件事都要断言：①跟随常量，调参不假失败；②有绝对下限，防止有人把它调回不可读的小尺寸。
    # 只跟随常量时，把 THUMB_MAX 改回 512 变异仍全绿（实测），等于没守行为。
    limit = image_proc.THUMB_MAX
    assert info is not None
    assert info["width"] <= limit and info["height"] <= limit
    assert info["width"] == limit, "长边应缩到 %d" % limit
    assert info["height"] == limit // 2, "必须保持 2:1 宽高比"
    assert limit >= 1024, "长边不得低于 1024：512 下手机截图正文不可读"
    assert info["bytes"] < info["orig_bytes"], "缩略图必须比原图小"
    assert Path(info["thumb_path"]).is_file()


def test_thumbnail_is_deduped_on_disk(tmp_path):
    data = _png((1, 2, 3))
    first = image_proc.process_image(data, tmp_path / "thumbs")
    second = image_proc.process_image(data, tmp_path / "thumbs")

    assert first["sha256"] == second["sha256"]
    assert first["thumb_path"] == second["thumb_path"], "同内容必须复用同一缩略图文件"
    files = list((tmp_path / "thumbs").rglob("*.webp"))
    assert len(files) == 1


def test_broken_image_returns_none(tmp_path):
    assert image_proc.process_image(b"not an image at all", tmp_path / "t") is None


def test_delete_thumb(tmp_path):
    info = image_proc.process_image(_png((5, 6, 7)), tmp_path / "thumbs")
    assert image_proc.delete_thumb(info["thumb_path"]) is True
    assert not Path(info["thumb_path"]).exists()
    assert image_proc.delete_thumb("/nonexistent/x.webp") is False
