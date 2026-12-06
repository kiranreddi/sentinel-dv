"""Regression tests for index snapshot, seed, and chronology correctness."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import sentinel_dv.server as server
from sentinel_dv.ids import generate_run_id, generate_test_id
from sentinel_dv.indexing.indexer import ArtifactIndexer
from sentinel_dv.indexing.store import IndexStore


def _index(root: Path, db_path: Path) -> None:
    ArtifactIndexer([str(root)], db_path).index_all()


def test_seeded_attempts_keep_their_own_failure(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    (root / "results.xml").write_text(
        """
        <testsuite name="nightly" timestamp="2026-05-01T00:00:00Z">
          <testcase name="axi_test" seed="11">
            <failure message="mismatch">expected 1 got 0</failure>
          </testcase>
          <testcase name="axi_test" seed="22"/>
        </testsuite>
        """,
        encoding="utf-8",
    )
    db_path = tmp_path / "idx.db"
    _index(root, db_path)

    with IndexStore(db_path) as store:
        tests, total = store.query_tests(page_size=10)
        assert total == 2
        by_seed = {test["seed"]: test for test in tests}
        assert by_seed[11]["status"] == "fail"
        assert by_seed[22]["status"] == "pass"
        failures, failure_total = store.query_failures(test_id=by_seed[11]["test_id"])
        assert failure_total == 1
        assert failures[0]["test_id"] == by_seed[11]["test_id"]
        passing, passing_total = store.query_failures(test_id=by_seed[22]["test_id"])
        assert passing == []
        assert passing_total == 0
        runs, _ = store.query_runs()
        assert runs[0]["chronology_source"] == "report"
        assert runs[0]["chronology_uncertain"] is False
        assert str(runs[0]["created_at"]).startswith("2026-05-01")


def test_latest_run_follows_artifact_time_not_filename(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    older = root / "results_z_pass.xml"
    newer = root / "results_a_fail.xml"
    older.write_text('<testsuite><testcase name="pass_case"/></testsuite>', encoding="utf-8")
    newer.write_text(
        '<testsuite><testcase name="fail_case"><failure message="boom">x</failure></testcase></testsuite>',
        encoding="utf-8",
    )
    os.utime(older, (1_700_000_000, 1_700_000_000))
    os.utime(newer, (1_700_000_100, 1_700_000_100))
    _index(root, tmp_path / "idx.db")

    with IndexStore(tmp_path / "idx.db") as store:
        runs, total = store.query_runs()
        assert total == 2
        assert runs[0]["status"] == "fail"
        assert runs[0]["chronology_source"] == "artifact_mtime"
        assert runs[0]["chronology_uncertain"] is True
        assert runs[1]["status"] == "pass"


def test_read_only_session_reopens_published_snapshot(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    first = root / "results_one.xml"
    second = root / "results_two.xml"
    first.write_text('<testsuite><testcase name="one"/></testsuite>', encoding="utf-8")
    second.write_text('<testsuite><testcase name="two"/></testsuite>', encoding="utf-8")
    db_path = tmp_path / "idx.db"
    _index(root, db_path)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"artifact_roots: [{root.as_posix()}]\nindex:\n  type: duckdb\n  path: {db_path.as_posix()}\n",
        encoding="utf-8",
    )

    try:
        server.init_server(cfg)
        assert server.get_store().count_runs() == 2
        second.unlink()
        _index(root, db_path)
        refreshed = server.get_store()
        assert refreshed.count_runs() == 1
        peer = IndexStore(db_path)
        peer.connect(read_only=True)
        assert peer.count_runs() == 1
        peer.close()
    finally:
        if server._store is not None:
            server._store.close()
        server._store = None
        server._store_token = None


def test_second_read_only_connection_does_not_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "idx.db"
    writer = IndexStore(db_path)
    writer.connect()
    run_id, run_full = generate_run_id(suite="nightly", ci_system="local", ci_build_id="1")
    writer.insert_run(run_id, run_full, "nightly", "2026-05-01T00:00:00Z", "pass")
    writer.close()

    first = IndexStore(db_path)
    second = IndexStore(db_path)
    first.connect(read_only=True)
    second.connect(read_only=True)
    assert first.count_runs() == second.count_runs() == 1
    first.close()
    second.close()


def test_writer_can_open_after_read_only_session(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    report = root / "results.xml"
    report.write_text('<testsuite><testcase name="one"/></testsuite>', encoding="utf-8")
    db_path = tmp_path / "idx.db"
    _index(root, db_path)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"artifact_roots: [{root.as_posix()}]\nindex:\n  type: duckdb\n  path: {db_path.as_posix()}\n",
        encoding="utf-8",
    )

    try:
        server.init_server(cfg)
        assert server.get_store().count_runs() == 1
        writer = IndexStore(db_path)
        writer.connect()
        writer.close()
        assert server.get_store().count_runs() == 1
    finally:
        if server._store is not None:
            server._store.close()
        server._store = None
        server._store_token = None


def test_run_diff_distinguishes_seeds_and_reports_limits(tmp_path: Path) -> None:
    db_path = tmp_path / "idx.db"
    store = IndexStore(db_path)
    store.connect()
    base_id, base_full = generate_run_id(suite="nightly", ci_system="local", ci_build_id="1")
    compare_id, compare_full = generate_run_id(suite="nightly", ci_system="local", ci_build_id="2")
    store.insert_run(base_id, base_full, "nightly", "2026-05-01T00:00:00Z", "fail")
    store.insert_run(compare_id, compare_full, "nightly", "2026-05-02T00:00:00Z", "fail")
    for seed, base_status, compare_status in (
        (1, "pass", "pass"),
        (2, "pass", "fail"),
        (3, "fail", "fail"),
    ):
        for run_id, run_full, status in (
            (base_id, base_full, base_status),
            (compare_id, compare_full, compare_status),
        ):
            test_id, test_full = generate_test_id(
                run_id_full=run_full,
                framework="cocotb",
                test_name="axi_test",
                seed=seed,
            )
            store.insert_test(
                test_id=test_id,
                test_id_full=test_full,
                run_id=run_id,
                framework="cocotb",
                name="axi_test",
                status=status,
                created_at="2026-05-01T00:00:00Z",
                seed=seed,
            )
    diff = store.diff_runs(base_id, compare_id)
    store.close()

    status_changes = [
        change for change in diff["test_changes"] if change["kind"] == "test_status_change"
    ]
    assert len(status_changes) == 1
    assert status_changes[0]["seed"] == 2
    assert status_changes[0]["base_status"] == "pass"
    assert status_changes[0]["compare_status"] == "fail"
    assert diff["limits"]["tests_truncated"] is False
    assert diff["limits"]["coverage_truncated"] is False


def test_missing_index_is_not_ready() -> None:
    with pytest.raises(RuntimeError, match="not initialized"):
        IndexStore("/no/such/sentinel.db").connect(read_only=True)
