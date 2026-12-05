"""The command-line runner must refuse, not fabricate, when a live measurement is impossible."""

from __future__ import annotations

from pathlib import Path

import pytest

from nexusai.core.config import get_settings
from nexusai.evaluation import cli

GOLDEN = Path(__file__).resolve().parents[3] / "eval" / "datasets" / "golden_v0.jsonl"


@pytest.fixture
def no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JINA_API_KEY", "")
    get_settings.cache_clear()


def test_without_a_jina_key_nothing_is_measured_and_no_report_is_written(
    no_key: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "dense.json"
    code = cli.main(["--golden", str(GOLDEN), "--out", str(out)])
    assert code == cli.EXIT_NOT_CONFIGURED
    assert not out.exists()
    assert "Nothing was measured" in capsys.readouterr().err


def test_the_message_never_contains_a_key_value(
    no_key: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["--golden", str(GOLDEN), "--out", str(tmp_path / "x.json")])
    assert "JINA_API_KEY" in capsys.readouterr().err
