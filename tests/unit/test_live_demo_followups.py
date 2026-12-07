"""Follow-ups from the v2.3.2 live demo on KVIPS Verilator logs."""

from __future__ import annotations

import json
from pathlib import Path

from sentinel_dv.adapters.assertion_reports import AssertionReportParser
from sentinel_dv.adapters.cocotb import CocotbParser
from sentinel_dv.adapters.uvm_log import UVMLogParser
from sentinel_dv.config import IndexConfig, SentinelDVConfig, set_config
from sentinel_dv.ids import generate_run_id, generate_test_id
from sentinel_dv.indexing.indexer import ArtifactIndexer
from sentinel_dv.indexing.store import IndexStore
from sentinel_dv.tools.core import get_coverage_trend, get_regression_health


def _stats() -> dict:
    return {
        "artifacts": 0,
        "runs": 0,
        "tests": 0,
        "failures": 0,
        "waveforms": 0,
        "assertions": 0,
        "assertion_failures": 0,
        "coverage": 0,
        "warnings": [],
    }


def test_cocotb_banner_is_not_a_test_named_status(tmp_path: Path) -> None:
    log = tmp_path / "banner.uvm.log"
    log.write_text(
        "** TEST STATUS SIM TIME\n"
        "UVM_INFO @ 0: reporter [RNTST] Running test axi4_ic_smoke_test\n",
        encoding="utf-8",
    )
    parsed = UVMLogParser().parse_log(log)
    assert parsed["test"]["name"] == "axi4_ic_smoke_test"

    banner_only = tmp_path / "status_only.uvm.log"
    banner_only.write_text("** TEST STATUS SIM TIME\n", encoding="utf-8")
    assert UVMLogParser().parse_log(banner_only)["test"] is None


def test_verilator_walltime_is_duration_ms(tmp_path: Path) -> None:
    log = tmp_path / "finish.uvm.log"
    log.write_text(
        "UVM_INFO @ 0: reporter [RNTST] Running test axi4_ic_smoke_test\n"
        "- Verilator: $finish at 9us; walltime 0.030 s; cpu 0.030 s\n",
        encoding="utf-8",
    )
    assert UVMLogParser().parse_log(log)["test"]["duration_ms"] == 30


def test_kvips_expected_fail_keeps_the_rule_name(tmp_path: Path) -> None:
    log = tmp_path / "assert.uvm.log"
    log.write_text(
        "KVIPS_EXPECTED_FAIL AXI4_SVA A12 @375000: burst type is illegal\n"
        '$error("APB_SVA P3: setup time violated")\n',
        encoding="utf-8",
    )
    parsed = AssertionReportParser().parse_log_assertions(log, "axi4_ic_smoke_test")
    by_name = {item["name"]: item for item in parsed["failures"]}
    assert by_name["AXI4_SVA A12"]["time_ns"] == 375
    assert "burst type is illegal" in by_name["AXI4_SVA A12"]["message"]
    assert by_name["APB_SVA P3"]["time_ns"] is None
    assert {item["name"] for item in parsed["assertions"]} == {"AXI4_SVA A12", "APB_SVA P3"}
    assert all(item["name"] for item in parsed["assertions"])


def test_uvm_build_folder_is_one_run_with_named_assertions(tmp_path: Path) -> None:
    root = tmp_path / "artifacts" / "kvips_axi4" / "7"
    root.mkdir(parents=True)
    for name in ("alpha", "beta"):
        (root / f"{name}.log").write_text(
            "** TEST STATUS SIM TIME\n"
            f"UVM_INFO @ 0: reporter [RNTST] Running test {name}\n"
            "Simulation seed: 4\n"
            "KVIPS_EXPECTED_FAIL AXI4_SVA A12 @375000: burst type is illegal\n"
            "- Verilator: $finish at 9us; walltime 0.030 s\n",
            encoding="utf-8",
        )
    db = tmp_path / "idx.db"
    indexer = ArtifactIndexer([str(tmp_path)], db)
    store = IndexStore(db)
    store.connect()
    try:
        stats = _stats()
        for log in sorted(root.glob("*.log")):
            indexer._index_uvm_log(store, log, stats)
            indexer._index_log_assertions(store, log, stats)
        assert store.count_runs() == 1
        run_id = store._conn.execute("SELECT run_id FROM runs").fetchone()[0]
        run = store.get_run(run_id)
        assert run is not None
        assert run["ci_system"] == "jenkins"
        assert run["ci_build_id"] == "7"
        tests, _total = store.query_tests(page=1, page_size=10)
        assert {test["name"] for test in tests} == {"alpha", "beta"}
        assert {test["name"] for test in tests}.isdisjoint({"STATUS"})
        assert all(test["duration_ms"] == 30 for test in tests)
        assertions, assertion_total = store.query_assertions(page=1, page_size=10)
        assert assertion_total == 1
        assert assertions[0]["name"] == "AXI4_SVA A12"
        failures, failure_total = store.query_assertion_failures(page=1, page_size=10)
        assert failure_total == 2
        assert failures
    finally:
        store.close()


def test_cocotb_vendor_comes_from_run_json_or_path(tmp_path: Path) -> None:
    recorded = tmp_path / "sim_out"
    recorded.mkdir()
    xml = recorded / "results.xml"
    xml.write_text(
        """<?xml version="1.0" ?>
        <testsuites>
          <testsuite name="apb" tests="1">
            <testcase classname="test_apb" name="test_write" time="0.019"/>
          </testsuite>
        </testsuites>
        """,
        encoding="utf-8",
    )
    (recorded / "run.json").write_text(
        json.dumps({"simulator": {"name": "Verilator 5.048"}}),
        encoding="utf-8",
    )
    parsed = CocotbParser().parse_junit_xml(xml)
    assert parsed["tests"][0]["simulator"] == "verilator"

    path_only = tmp_path / "cocotb_verilator"
    path_only.mkdir()
    path_xml = path_only / "results.xml"
    path_xml.write_text(xml.read_text(encoding="utf-8"), encoding="utf-8")
    parsed = CocotbParser().parse_junit_xml(path_xml)
    assert parsed["tests"][0]["simulator"] == "verilator"


def test_one_run_does_not_mix_coverage_kinds(tmp_path: Path) -> None:
    set_config(
        SentinelDVConfig(
            artifact_roots=[str(tmp_path)],
            index=IndexConfig(path=str(tmp_path / "trend.db")),
        )
    )
    store = IndexStore(tmp_path / "trend.db")
    store.connect()
    try:
        run_id, run_full = generate_run_id(suite="nightly", ci_system="local", ci_build_id="1")
        store.insert_run(run_id, run_full, "nightly", "2026-05-01T00:00:00Z", "pass")
        store.insert_coverage_summary(
            run_id,
            "code",
            [{"name": "line", "scope": "top", "covered": 70.0}],
        )
        store.insert_coverage_summary(
            run_id,
            "functional",
            [{"name": "bins", "scope": "top", "covered": 83.0}],
        )
        result = get_coverage_trend(store, suite="nightly")
        assert result["summary"]["runs_analysed"] == 1
        assert result["summary"]["total_delta_pct"] == 0.0
        assert result["summary"]["direction"] == "stable"
        assert "+13" not in result["note"]
        assert "Coverage stable" in result["note"]
    finally:
        store.close()


def test_diff_matches_leftover_tests_by_name_when_seeds_differ(tmp_path: Path) -> None:
    store = IndexStore(tmp_path / "diff.db")
    store.connect()
    try:
        base_id, base_full = generate_run_id(suite="nightly", ci_system="local", ci_build_id="1")
        compare_id, compare_full = generate_run_id(
            suite="nightly", ci_system="local", ci_build_id="2"
        )
        store.insert_run(base_id, base_full, "nightly", "2026-05-01T00:00:00Z", "pass")
        store.insert_run(compare_id, compare_full, "nightly", "2026-05-02T00:00:00Z", "fail")
        for run_id, run_full, seed, status in (
            (base_id, base_full, 11, "pass"),
            (compare_id, compare_full, 99, "fail"),
        ):
            test_id, test_full = generate_test_id(
                run_id_full=run_full,
                framework="cocotb",
                test_name="test_apb_write",
                seed=seed,
            )
            store.insert_test(
                test_id=test_id,
                test_id_full=test_full,
                run_id=run_id,
                framework="cocotb",
                name="test_apb_write",
                status=status,
                created_at="2026-05-01T00:00:00Z",
                seed=seed,
            )
        diff = store.diff_runs(base_id, compare_id)
        changes = diff["test_changes"]
        assert [change["kind"] for change in changes] == ["test_status_change"]
        change = changes[0]
        assert change["match"] == "name"
        assert change["base_seed"] == 11
        assert change["compare_seed"] == 99
        assert change["base_status"] == "pass"
        assert change["compare_status"] == "fail"
    finally:
        store.close()


def test_health_response_has_no_emoji(tmp_path: Path) -> None:
    set_config(
        SentinelDVConfig(
            artifact_roots=[str(tmp_path)],
            index=IndexConfig(path=str(tmp_path / "health.db")),
        )
    )
    store = IndexStore(tmp_path / "health.db")
    store.connect()
    try:
        result = get_regression_health(store)
        text = json.dumps(result)
        assert result["band_symbol"] == result["band"]
        assert result["note"].startswith("Health score:")
        for emoji in ("✅", "🟡", "🟠", "🔴"):
            assert emoji not in text
    finally:
        store.close()
