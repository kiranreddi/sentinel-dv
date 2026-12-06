"""Tests for sentinel-dv-index CLI (__main__)."""

from __future__ import annotations

from pathlib import Path
from xml.etree.ElementTree import ParseError

import pytest

from sentinel_dv.indexing import __main__ as indexing_cli
from sentinel_dv.indexing.store import IndexStore


def test_index_cli_requires_index_all(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"artifact_roots: [{tmp_path!s}]\nindex:\n  type: duckdb\n  path: {tmp_path / 'idx.db'}\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        indexing_cli.main(["--config", str(cfg)])
    assert exc.value.code == 2
    assert "Nothing to do" in capsys.readouterr().err


def test_index_cli_missing_config_exits(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        indexing_cli.main(["--config", str(tmp_path / "missing.yaml"), "--index-all"])
    assert exc.value.code == 1


def test_index_cli_index_all_empty_roots(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"artifact_roots: [{tmp_path!s}]\nindex:\n  type: duckdb\n  path: {tmp_path / 'idx.db'}\n",
        encoding="utf-8",
    )
    indexing_cli.main(["--config", str(cfg), "--index-all"])
    out = capsys.readouterr().out
    assert "Indexed runs=" in out


def test_failed_rebuild_preserves_previous_index(tmp_path: Path) -> None:
    artifacts = tmp_path / "inputs"
    artifacts.mkdir()
    report = artifacts / "junit.xml"
    report.write_text('<testsuite><testcase name="burst"/></testsuite>', encoding="utf-8")
    db_path = tmp_path / "idx.db"
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "artifact_roots:\n"
        f"  - {artifacts.as_posix()}\n"
        "index:\n"
        "  type: duckdb\n"
        f"  path: {db_path.as_posix()}\n",
        encoding="utf-8",
    )
    args = ["--config", str(cfg), "--index-all"]

    indexing_cli.main(args)
    report.write_text("<testsuite><testcase", encoding="utf-8")
    with pytest.raises(ParseError):
        indexing_cli.main(args)

    with IndexStore(db_path) as store:
        tests, total = store.query_tests()
        assert total == 1
        assert tests[0]["name"] == "burst"
    assert not list(tmp_path.glob(".sentinel-dv-index-*"))

    report.write_text('<testsuite><testcase name="wrap"/></testsuite>', encoding="utf-8")
    indexing_cli.main(args)
    with IndexStore(db_path) as store:
        tests, total = store.query_tests()
        assert total == 1
        assert tests[0]["name"] == "wrap"
