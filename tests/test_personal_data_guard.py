import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "guard", Path(__file__).resolve().parents[1] / "scripts" / "check_personal_data.py"
)
assert _spec and _spec.loader
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def test_blocks_personal_files() -> None:
    bad = guard.violations(
        [
            "workspace/style/style_guide.v1.md",
            "workspace/settings.toml",
            "config/secrets.toml",
            "data/inkloop.db",
            "workspace\\topics.csv",
        ]
    )
    assert len(bad) == 5


def test_allows_examples_and_code() -> None:
    assert (
        guard.violations(
            [
                "config/secrets.example.toml",
                "workspace.example/settings.toml",
                "src/inkloop/config.py",
            ]
        )
        == []
    )
