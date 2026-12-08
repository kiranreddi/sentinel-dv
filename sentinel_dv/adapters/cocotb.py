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


def _run_records(xml_path: Path) -> list[Path]:
    """KVIPS writes ``run.json`` or ``<test>.seed<N>.run.json`` beside the results."""
    directory = xml_path.parent
    records = []
    direct = directory / "run.json"
    if direct.is_file():
        records.append(direct)
    records.extend(path for path in sorted(directory.glob("*.run.json")) if path not in records)
    return records


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _dut_top_near_results(directory: Path) -> str | None:
    """Verilator's generated makefile names the HDL toplevel as its default target."""
    for makefile in sorted(directory.glob("V*.mk")):
        try:
            head = makefile.read_text(encoding="utf-8", errors="replace").splitlines()[:20]
        except OSError:
            continue
        for line in head:
            match = re.match(r"default:\s+([A-Za-z_][\w]*)\s*$", line)
            if match and match.group(1) not in {"all", "default"}:
                return match.group(1)
    for log_name in ("simulator.log", "run.log"):
        log_path = directory / log_name
        if not log_path.is_file():
            continue
        try:
            head = log_path.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            continue
        match = re.search(
            r"(?:--top-module|COCOTB_TOPLEVEL|TOPLEVEL)\s*[= ]\s*([A-Za-z_][\w]*)",
            head,
        )
        if match:
            return match.group(1)
    return None


def _sim_context_from_results(xml_path: Path) -> tuple[str | None, str | None, str | None]:
    """Return vendor, version, and HDL toplevel for a cocotb results file.

    ``cocotb_verilator`` does not match ``\\bverilator\\b`` because the underscore
    is a word character, and results.xml class names usually omit the vendor.
    """
    vendor: str | None = None
    version: str | None = None
    parts = [str(xml_path)]
    for record in _run_records(xml_path):
        data = _read_json(record)
        simulator = data.get("simulator")
        sim_name = ""
        if isinstance(simulator, dict):
            sim_name = str(simulator.get("name") or "")
            if not version:
                version = str(simulator.get("version") or "") or None
        elif isinstance(simulator, str):
            sim_name = simulator
        parts.append(sim_name)
        if vendor is None:
            vendor = _detect_sim_vendor(sim_name, "")
        if data.get("dut_top") or data.get("hdl_toplevel") or data.get("toplevel"):
            parts.append(
                str(data.get("dut_top") or data.get("hdl_toplevel") or data.get("toplevel"))
            )
    blob = " ".join(parts)
    if vendor is None:
        vendor = _detect_sim_vendor(blob, "")
    if vendor is None and "verilator" in blob.lower():
        vendor = "verilator"
    dut_top = None
    for record in _run_records(xml_path):
        data = _read_json(record)
        dut_top = data.get("dut_top") or data.get("hdl_toplevel") or data.get("toplevel")
        if dut_top:
            dut_top = str(dut_top)
            break
    if not dut_top:
        dut_top = _dut_top_near_results(xml_path.parent)
    return vendor, version, dut_top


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
        context_vendor, context_version, context_top = _sim_context_from_results(xml_path)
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
                "sim_version": context_version,
                "dut_top": context_top,
                "dut": None,
                "evidence": evidence,
            }
            tests.append(test)

        return {
            "tests": tests,
            "failures": failures,
            "report_timestamp": _latest_raw_timestamp(report_stamps),
        }
