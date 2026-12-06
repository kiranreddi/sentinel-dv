"""Regression tests for the security and index-correctness review."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from sentinel_dv.adapters.live_sim import LiveSimAdapter, LiveStatusError
from sentinel_dv.adapters.uvm_log import UVMLogParser
from sentinel_dv.config import AdaptersConfig, SentinelDVConfig, set_config
from sentinel_dv.indexing.indexer import ArtifactIndexer
from sentinel_dv.indexing.store import IndexStore
from sentinel_dv.tools import core
from sentinel_dv.tools.errors import ToolError


def test_created_at_ms_backfill_covers_runs(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    with IndexStore(db) as store:
        store.insert_run("r1", "r1_full", "nightly", "2026-01-25T14:00:00Z", "pass")
        store._conn.execute("UPDATE runs SET created_at_ms = NULL")
        store._migrate_schema()
        row = store._conn.execute("SELECT created_at_ms FROM runs WHERE run_id = 'r1'").fetchone()
        assert row is not None
        assert row[0] is not None
        summary = store.regression_summary("nightly", window_days=30, as_of="2026-02-01T00:00:00Z")
        assert [run["run_id"] for run in summary["runs"]] == ["r1"]


def test_index_all_creates_missing_parent(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    db = tmp_path / "missing" / "parent" / "index.db"
    stats = ArtifactIndexer([str(root)], db).index_all()
    assert db.is_file()
    assert stats["runs"] == 0


def test_sim_status_rejects_paths_outside_artifact_roots(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    (root / "nightly").mkdir(parents=True)
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"suite": "nightly", "phase": "running"}))
    set_config(
        SentinelDVConfig(
            artifact_roots=[str(root)],
            adapters=AdaptersConfig(live_sim=True),
        )
    )
    with IndexStore(tmp_path / "index.db") as store:
        with pytest.raises(ToolError) as exc:
            core.get_sim_status(store, status_path=str(secret))
        assert exc.value.code == "NOT_FOUND"

        link = root / "nightly" / "live_status.json"
        link.symlink_to(secret)
        adapter = LiveSimAdapter([root])
        assert adapter.read(suite="nightly") is None


def test_sim_status_rejects_oversized_file(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    status = root / "nightly" / "live_status.json"
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps({"suite": "nightly", "phase": "running", "pad": "x" * 64}))
    adapter = LiveSimAdapter([root], max_bytes=32)
    with pytest.raises(LiveStatusError) as exc:
        adapter.read(suite="nightly")
    assert exc.value.code == "LIMIT_EXCEEDED"


def test_uvm_topology_and_failure_extract(tmp_path: Path) -> None:
    log = tmp_path / "counter.uvm.log"
    log.write_text(
        "\n".join(
            [
                "UVM_INFO @ 0 ns: (uvm_test_top) [TEST] Running test test_counter_sim",
                "UVM_INFO @ 100ns: uvm_test_top.env.agent.monitor [ENV] monitor active",
                "UVM_ERROR @ 1250ns: uvm_test_top.env.scoreboard [SCB] password=supersecret",
            ]
        )
    )
    parsed = UVMLogParser().parse_log(log)
    topology = parsed["topology"]["uvm"]
    assert topology["test_class"] == "test_counter_sim"
    assert "env" in topology["envs"]
    assert any(name.endswith("monitor") for name in topology["monitors"])
    assert any(name.endswith("scoreboard") for name in topology["scoreboards"])
    extract = parsed["failures"][0]["evidence"][0]["extract"]
    assert extract
    assert "supersecret" not in extract
    assert "password=<REDACTED>" in extract


def test_sva_status_is_normalized(tmp_path: Path) -> None:
    report = tmp_path / "axi_sva.json"
    report.write_text(
        json.dumps(
            {
                "sva_status": [
                    {"name": "ready_stable", "status": "pass", "attempts": 2, "failures": 5}
                ]
            }
        )
    )
    indexer = ArtifactIndexer([str(tmp_path)], tmp_path / "index.db")
    stats = {"assertions": 0, "assertion_failures": 0}
    with IndexStore(tmp_path / "index.db") as store:
        indexer._index_sva_status_artifact(store, report, stats)  # type: ignore[arg-type]
        rows = store.query_sva_run_status(status_filter="passing")
        assert len(rows) == 1
        assert rows[0]["pass_count"] == 0
        assert rows[0]["fail_count"] == 5


def test_log_assertion_failure_links_existing_assertion(tmp_path: Path) -> None:
    indexer = ArtifactIndexer([str(tmp_path)], tmp_path / "index.db")
    stats = {"assertions": 0, "assertion_failures": 0}
    with IndexStore(tmp_path / "index.db") as store:
        store.insert_assertion(
            assertion_id="a_real",
            assertion_id_full="a_real_full",
            language="sva",
            name="ready_stable",
            scope="tb",
            file="dut.sv",
            line=10,
            signals=[],
        )
        indexer._persist_assertion_bundle(
            store,
            {"assertions": [], "failures": [{"name": "ready_stable", "message": "failed"}]},
            "t1",
            "r1",
            "t1_full",
            stats,  # type: ignore[arg-type]
        )
        row = store._conn.execute("SELECT assertion_id FROM assertion_failures").fetchone()
        assert row is not None
        assert row[0] == "a_real"
        assert stats["assertions"] == 0


def test_shared_store_queries_are_serialized(tmp_path: Path) -> None:
    errors: list[BaseException] = []

    def worker(store: IndexStore) -> None:
        try:
            for _ in range(30):
                store.count_runs()
                store.get_run("r1")
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    with IndexStore(tmp_path / "index.db") as store:
        store.insert_run("r1", "r1_full", "nightly", "2026-01-25T14:00:00Z", "pass")
        threads = [threading.Thread(target=worker, args=(store,)) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert errors == []
