from pathlib import Path

import pytest
from PIL import Image

from inkloop.core import cover as cover_mod


def test_is_valid_jpeg_requires_decodable_scan_data(tmp_path: Path) -> None:
    image = Image.new("RGB", (64, 64))
    image.putdata(
        [
            ((x * 13 + y * 7) % 256, (x * 3 + y * 17) % 256, (x * 29 + y * 5) % 256)
            for y in range(64)
            for x in range(64)
        ]
    )
    valid = tmp_path / "valid.jpg"
    image.save(valid, "JPEG")
    assert cover_mod.is_valid_jpeg(valid)

    truncated = tmp_path / "truncated.jpg"
    truncated.write_bytes(valid.read_bytes()[:-20])
    with Image.open(truncated) as opened:
        opened.verify()  # The header check succeeds despite missing scan data.
    assert not cover_mod.is_valid_jpeg(truncated)


def test_find_songti_prefers_source_han_serif(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "SourceHanSerifCN-Regular.otf"
    source.write_bytes(b"")
    simsun = tmp_path / "simsun.ttc"
    simsun.write_bytes(b"")
    monkeypatch.setattr(cover_mod, "SOURCE_HAN_SERIF_CANDIDATES", [str(source), str(simsun)])
    assert cover_mod.find_songti() == source


def test_find_songti_missing_source_han_does_not_fallback_to_simsun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    simsun = tmp_path / "simsun.ttc"
    simsun.write_bytes(b"")
    missing = tmp_path / "SourceHanSerifCN-Regular.otf"
    monkeypatch.setattr(cover_mod, "SOURCE_HAN_SERIF_CANDIDATES", [str(missing)])
    assert cover_mod.find_songti() is None
