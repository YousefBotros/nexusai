"""P7-02: `python -m nexusai.evaluation.cli run|report|compare`: nothing is sent without --yes,
nothing is measured without keys, and the report files come from the stored run."""

from __future__ import annotations

from pathlib import Path

import pytest

from nexusai.core.config import get_settings
from nexusai.evaluation import cli
from nexusai.evaluation.answer_eval import run_evaluation
from nexusai.evaluation.run_cli import build_reports, incomplete_exit_code, write_files
from tests.evaluation.test_answer_eval import ITEMS, World, service, spec
from tests.evaluation.test_answer_eval import world as world  # noqa: F401  (fixture)

GOLDEN = Path(__file__).resolve().parents[2] / "eval" / "datasets" / "golden_v1.jsonl"


@pytest.fixture
def no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("JINA_API_KEY", "")
    get_settings.cache_clear()


def test_without_yes_the_plan_is_printed_and_nothing_is_sent(
    no_keys: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(["run", "--label", "x", "--golden", str(GOLDEN), "--limit", "5"])

    out = capsys.readouterr().out
    assert code == 0
    assert "5 items from golden_v1.jsonl" in out
    assert "gemini_generate: 5" in out
    assert "Nothing was sent" in out


def test_with_yes_and_no_keys_nothing_is_measured(
    no_keys: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(["run", "--label", "x", "--golden", str(GOLDEN), "--yes"])

    assert code == cli.EXIT_NOT_CONFIGURED
    assert "Nothing was measured" in capsys.readouterr().err


def test_an_unknown_item_id_is_refused(no_keys: None, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(["run", "--label", "x", "--golden", str(GOLDEN), "--items", "G001,G999"])

    assert code == 3
    assert "G999" in capsys.readouterr().err


def test_items_can_be_chosen_by_category(no_keys: None, capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["run", "--label", "x", "--golden", str(GOLDEN), "--category", "multi_turn"])

    out = capsys.readouterr().out
    assert "4 items" in out
    assert "gemini_rewrite: 4" in out


async def test_the_report_and_the_comparison_are_written_from_the_stored_runs(
    world: World, tmp_path: Path
) -> None:
    await run_evaluation(world.sessions, service(world), ITEMS, spec(tmp_path))
    new = await run_evaluation(
        world.sessions, service(world, answer_hotel=False), ITEMS, spec(tmp_path, "second")
    )

    files = await build_reports(world.sessions, new, compare_to="latest")
    written = write_files(tmp_path / "reports", files)

    names = sorted(p.name for p in written)
    assert names[0].startswith("compare-") and names[1].startswith("run-")
    assert all("-second-" in n for n in names)
    assert "compared with `baseline`" in (tmp_path / "reports" / names[0]).read_text()


def test_a_run_with_errored_items_exits_non_zero(capsys: pytest.CaptureFixture[str]) -> None:
    assert incomplete_exit_code(["answered", "error", "abstained"]) == 1
    assert "1 of 3 items errored" in capsys.readouterr().err


def test_a_run_without_errors_exits_zero() -> None:
    assert incomplete_exit_code(["answered", "abstained"]) == 0
