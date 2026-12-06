"""Fixes found by indexing real KVIPS Verilator runs."""

from __future__ import annotations

from pathlib import Path

from sentinel_dv.adapters.cocotb import CocotbParser
from sentinel_dv.adapters.uvm_log import UVMLogParser
from sentinel_dv.normalization.redaction import Redactor
from sentinel_dv.taxonomy_engine import classify_failure


def test_unitless_uvm_time_is_picoseconds_not_femtoseconds(tmp_path: Path) -> None:
    log = tmp_path / "ic.uvm.log"
    log.write_text(
        "UVM_INFO @ 0: reporter [RNTST] Running test axi4_ic_smoke_test\n"
        "UVM_ERROR /src/scoreboard.svh(42) @ 5000000: uvm_test_top.sb [SB] "
        "read data 0xaa became 0xab at addr 0x10\n"
        "- Verilator: $finish at 5us\n"
    )
    parsed = UVMLogParser().parse_log(log)
    failure = parsed["failures"][0]
    assert failure["time_ns"] == 5000
    assert failure["category"] == "scoreboard"
    assert parsed["test"]["simulator"] == "verilator"


def test_explicit_nanosecond_unit_is_kept(tmp_path: Path) -> None:
    log = tmp_path / "counter.uvm.log"
    log.write_text(
        "UVM_ERROR @ 1250ns: uvm_test_top.env.scoreboard [SCB] "
        "DATA MISMATCH: expected count=3 got 5\n"
    )
    parsed = UVMLogParser().parse_log(log)
    assert parsed["failures"][0]["time_ns"] == 1250
    assert parsed["failures"][0]["category"] == "scoreboard"


def test_cocotb_seed_comes_from_suite_property_and_skipped_is_not_pass(tmp_path: Path) -> None:
    xml = tmp_path / "results.xml"
    xml.write_text("""<?xml version="1.0" encoding="utf-8"?>
        <testsuites>
          <testsuite name="test_ram" tests="3" failures="1" skipped="1">
            <property name="random_seed" value="42"/>
            <testcase classname="test_ram" name="read_hit" time="0.2"/>
            <testcase classname="test_ram" name="read_miss" time="">
              <failure message="AssertionError: expected 0x10 got 0x00" type="AssertionError"/>
            </testcase>
            <testcase classname="test_ram" name="not_ready" time="0">
              <skipped message="not selected"/>
            </testcase>
          </testsuite>
        </testsuites>
        """)
    parsed = CocotbParser().parse_junit_xml(xml)
    by_name = {test["name"].split(".")[-1]: test for test in parsed["tests"]}
    assert by_name["read_hit"]["seed"] == 42
    assert by_name["read_hit"]["status"] == "pass"
    assert by_name["read_miss"]["seed"] == 42
    assert by_name["read_miss"]["status"] == "fail"
    assert by_name["read_miss"]["duration_ms"] == 0
    assert by_name["not_ready"]["status"] == "skipped"
    assert parsed["failures"][0]["category"] == "assertion"
    assert parsed["failures"][0]["seed"] == 42


def test_cocotb_seed_from_testcase_property_and_system_err(tmp_path: Path) -> None:
    xml = tmp_path / "results.xml"
    xml.write_text("""<?xml version="1.0" encoding="utf-8"?>
        <testsuites>
          <testsuite name="test_ram">
            <testcase classname="test_ram" name="from_property" time="0.1">
              <properties>
                <property name="random_seed" value="7"/>
              </properties>
            </testcase>
            <testcase classname="test_ram" name="from_stderr" time="0.1">
              <system-err>Test failed with COCOTB_RANDOM_SEED=99</system-err>
            </testcase>
          </testsuite>
        </testsuites>
        """)
    parsed = CocotbParser().parse_junit_xml(xml)
    seeds = {test["name"].split(".")[-1]: test["seed"] for test in parsed["tests"]}
    assert seeds == {"from_property": 7, "from_stderr": 99}


def test_path_redaction_covers_workspace_and_tmp() -> None:
    redactor = Redactor(redact_paths=True)
    text = "log=/workspace/kvips/sim.log also /tmp/secret.log and ~/workspace/test.log"
    redacted = redactor.redact(text)
    assert "/workspace/kvips/sim.log" not in redacted
    assert "/tmp/secret.log" not in redacted
    assert "~/workspace/test.log" not in redacted
    assert redacted.count("<PATH>") == 3


def test_scoreboard_error_count_is_not_unknown() -> None:
    result = classify_failure(
        message="[IC] system scoreboard counted 168 errors",
        severity="UVM_ERROR",
        component="uvm_test_top",
        framework="uvm",
    )
    assert result.category == "scoreboard"


def test_scoreboard_component_is_not_filed_as_unknown() -> None:
    result = classify_failure(
        message="manager 0: READ id=0x0 addr=0x1928",
        severity="UVM_ERROR",
        component="uvm_test_top.env.scoreboard",
        framework="uvm",
    )
    assert result.category == "scoreboard"
