from pathlib import Path

import pytest

from inkloop.core import cover as cover_mod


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
