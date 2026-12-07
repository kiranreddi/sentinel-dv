"""
JUnit XML and cocotb test result parser for Sentinel DV.

Parses JUnit XML output from various frameworks and simulators:
- cocotb (Python-based)
- UVM/SystemVerilog test suites exported as JUnit (VCS, Questa, Xcelium)
- Verilator-based testbenches

Extracts:
- Test results (pass/fail status)
- Failure events from exceptions / UVM errors
- Test metadata (seed, simulator, duration)
"""

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from sentinel_dv.normalization.redaction import Redactor
from sentinel_dv.taxonomy_engine import classify_failure
from sentinel_dv.utils.bounded_text import truncate_text
from sentinel_dv.utils.time import normalize_timestamp

# Patterns to detect simulator from classname or test name
_SIM_VENDOR_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bvcs\b", re.IGNORECASE), "vcs"),
    (re.compile(r"\bquesta\b|\bvsim\b|\bmodelsim\b", re.IGNORECASE), "questa"),
    (re.compile(r"\bxcelium\b|\bxrun\b|\bcadence\b", re.IGNORECASE), "xcelium"),
    (re.compile(r"\bverilator\b", re.IGNORECASE), "verilator"),
    (re.compile(r"\briviera\b|\baldec\b", re.IGNORECASE), "riviera"),
]

# Patterns to detect UVM (vs cocotb) test suites from JUnit XML
_UVM_CLASSNAME_PATTERNS = re.compile(
    r"(?:uvm|svt|regr|regression|_test|_sim|_tb)\b",
    re.IGNORECASE,
)


def _detect_framework(classname: str, name: str) -> str:
    """Detect test framework from classname and test name."""
    combined = f"{classname} {name}"
    if _UVM_CLASSNAME_PATTERNS.search(combined):
        return "uvm"
    return "cocotb"


def _detect_sim_vendor(classname: str, name: str, xml_classname: str = "") -> str | None:
    """Detect simulator vendor from classname, test name, or attribute."""
    combined = f"{classname} {name} {xml_classname}"
    for pat, vendor in _SIM_VENDOR_PATTERNS:
        if pat.search(combined):
            return vendor
    return None


def _vendor_from_results(xml_path: Path) -> str | None:
    """Read the simulator from a sibling run.json or from the results path.

    ``cocotb_verilator`` does not match ``\\bverilator\\b`` because the underscore
    is a word character, and results.xml class names usually omit the vendor.
    """
    parts = [str(xml_path)]
    record = xml_path.with_name("run.json")
    if record.is_file():
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        simulator = data.get("simulator") if isinstance(data, dict) else None
        if isinstance(simulator, dict):
            parts.append(str(simulator.get("name") or ""))
        elif isinstance(simulator, str):
            parts.append(simulator)
    blob = " ".join(parts)
    found = _detect_sim_vendor(blob, "")
    if found:
        return found
    if "verilator" in blob.lower():
        return "verilator"
    return None


def _extract_seed_from_name(test_name: str) -> int | None:
    """Extract seed appended to test name: test_name_SEED or test_name.SEED."""
    m = re.search(r"[_.](\d{5,})$", test_name)
    if m:
        return int(m.group(1))
    return None


def _strip_seed_from_name(test_name: str) -> str:
    """Remove trailing seed suffix to get the base test name."""
    return re.sub(r"[_.](\d{5,})$", "", test_name)


_SEED_PROPERTY_NAMES = ("random_seed", "seed", "cocotb_random_seed")


def _element_properties(element: ET.Element) -> dict[str, list[str]]:
    """Return JUnit properties on this element as name -> values.

    Cocotb writes ``random_seed`` either as ``testcase/properties/property``
    or as a direct ``testsuite/property`` child.
    """
    props: dict[str, list[str]] = {}
    for prop in (
        *element.findall("./properties/property"),
        *element.findall("./property"),
    ):
        name = (prop.get("name") or "").strip()
        if not name:
            continue
        value = prop.get("value")
        if value is None:
            value = prop.text
        if value is None:
            continue
        props.setdefault(name, []).append(value.strip())
    return props


def _seed_from_properties(props: dict[str, list[str]]) -> int | None:
    """Read a cocotb random seed from a property map."""
    for name in _SEED_PROPERTY_NAMES:
        for value in props.get(name, []):
            if value.isdigit():
                return int(value)
    return None


def _seed_from_captured_output(testcase: ET.Element) -> int | None:
    """Read ``COCOTB_RANDOM_SEED=`` from system-out or system-err."""
    for tag in ("system-err", "system-out"):
        node = testcase.find(tag)
        if node is None or not node.text:
            continue
        match = re.search(r"COCOTB_RANDOM_SEED=(\d+)", node.text)
        if match:
            return int(match.group(1))
    return None


def _ancestor_seed(testcase: ET.Element, parents: dict[ET.Element, ET.Element]) -> int | None:
    """Use a suite-level random_seed when the testcase does not carry one."""
    node: ET.Element | None = parents.get(testcase)
    while node is not None:
        seed = _seed_from_properties(_element_properties(node))
        if seed is not None:
            return seed
        node = parents.get(node)
    return None


def _split_artifact_property(values: list[str]) -> list[str]:
    """Split common pytest/JUnit artifact properties into individual paths."""
    paths: list[str] = []
    for value in values:
        for item in re.split(r"[\n;,]+", value):
            item = item.strip()
            if item:
                paths.append(item)
    return paths


def _latest_raw_timestamp(values: list[str]) -> str | None:
    """Keep the latest parseable JUnit timestamp, preserving its original text."""
    latest: tuple[str, str] | None = None
    for value in values:
        normalized = normalize_timestamp(value)
        if normalized is None:
            continue
        if latest is None or normalized > latest[0]:
            latest = (normalized, value)
    return latest[1] if latest else None


class CocotbParser:
    """
    Parser for JUnit XML test results (cocotb, UVM regression, Verilator).

    Supports:
    - JUnit XML output (cocotb, Questa, VCS, Xcelium regressions)
    - Python exception traces
    """

    def __init__(self, redactor: Redactor | None = None):
        """
        Initialize parser.

        Args:
            redactor: Redactor instance
        """
        self.redactor = redactor or Redactor()

    def parse_junit_xml(self, xml_path: Path) -> dict:
        """
        Parse JUnit XML output from cocotb, UVM regression runners, or Verilator.

        Automatically detects framework (cocotb vs uvm) from classname/test name patterns.
        Extracts simulator vendor, seed, and duration.

        Args:
            xml_path: Path to results.xml / TestResults.xml / junit.xml file

        Returns:
            Dictionary with tests and failures
        """
        tree = ET.parse(xml_path)
        root = tree.getroot()

        tests = []
        failures = []
        report_stamps: list[str] = []
        context_vendor = _vendor_from_results(xml_path)
        if root.get("timestamp"):
            report_stamps.append(root.get("timestamp", ""))
        for suite in root.findall(".//testsuite"):
            if suite.get("timestamp"):
                report_stamps.append(suite.get("timestamp", ""))

        parents = {child: parent for parent in root.iter() for child in list(parent)}

        # Parse each testcase
        for testcase in root.findall(".//testcase"):
            name = testcase.get("name", "unknown")
            classname = testcase.get("classname", "")
            raw_time = testcase.get("time") or "0"
            try:
                time_sec = float(raw_time)
            except ValueError:
                time_sec = 0.0
            properties = _element_properties(testcase)
            seed_str = testcase.get("seed")
            seed_val = int(seed_str) if seed_str and seed_str.isdigit() else None
            if seed_val is None:
                seed_val = _seed_from_properties(properties)
            if seed_val is None:
                seed_val = _ancestor_seed(testcase, parents)
            if seed_val is None:
                seed_val = _seed_from_captured_output(testcase)
            # Inherit simulator from parent testsuite if not on testcase
            parent_ts = parents.get(testcase)
            sim_attr = testcase.get("simulator") or (
                parent_ts.get("simulator") if parent_ts is not None else None
            )

            # Auto-detect framework and simulator
            framework = _detect_framework(classname, name)
            if sim_attr is None:
                sim_attr = _detect_sim_vendor(classname, name)
            if sim_attr is None:
                sim_attr = context_vendor

            # Extract seed from test name if not already found
            if seed_val is None:
                seed_val = _extract_seed_from_name(name)

            # Use base test name (without seed suffix) for cleaner naming
            base_name = _strip_seed_from_name(f"{classname}.{name}" if classname else name)
            test_artifacts = _split_artifact_property(
                properties.get("test_artifacts", [])
                + properties.get("artifacts", [])
                + properties.get("artifact", [])
            )
            evidence = [
                {
                    "kind": "artifact",
                    "path": xml_path.name,
                    "span": None,
                    "extract": None,
                    "hash": None,
                }
            ]
            evidence.extend(
                {
                    "kind": "log" if artifact.lower().endswith(".log") else "artifact",
                    "path": artifact,
                    "span": None,
                    "extract": None,
                    "hash": None,
                }
                for artifact in test_artifacts
            )

            # Check for failure/error elements
            failure_elem = testcase.find("failure")
            error_elem = testcase.find("error")

            skipped_elem = testcase.find("skipped")

            if failure_elem is not None or error_elem is not None:
                status = "fail"
                elem = failure_elem if failure_elem is not None else error_elem
                assert elem is not None

                message = elem.get("message", "")
                details = elem.text or ""

                # Classify failure
                taxonomy = classify_failure(
                    message=message + "\n" + details, severity="error", framework=framework
                )

                # Create failure event dict (IDs added during indexing)
                failure = {
                    "test_name": base_name,
                    "seed": seed_val,
                    "severity": taxonomy.severity,
                    "category": taxonomy.category,
                    "summary": self.redactor.redact(truncate_text(message, 200)),
                    "message": self.redactor.redact(truncate_text(details, 2000)),
                    "time_ns": None,
                    "phase": None,
                    "component": None,
                    "tags": taxonomy.tags,
                    "evidence": [
                        {
                            **item,
                            "extract": (
                                self.redactor.redact(truncate_text(details, 1000))
                                if item["path"] == xml_path.name
                                else item.get("extract")
                            ),
                        }
                        for item in evidence
                    ],
                }
                failures.append(failure)
            elif skipped_elem is not None:
                status = "skipped"
            else:
                status = "pass"

            # Create test case dict (IDs and run ref added during indexing)
            test = {
                "name": base_name,
                "status": status,
                "framework": framework,
                "duration_ms": int(time_sec * 1000),  # Convert to ms
                "seed": seed_val,
                "simulator": sim_attr,
                "dut": None,
                "evidence": evidence,
            }
            tests.append(test)

        return {
            "tests": tests,
            "failures": failures,
            "report_timestamp": _latest_raw_timestamp(report_stamps),
        }
