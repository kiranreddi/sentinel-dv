"""
UVM log parser adapter for Sentinel DV.

Parses UVM simulation logs and extracts:
- Test information (name, status, duration)
- Failure events (UVM_ERROR, UVM_FATAL, etc.)
- Topology information (component hierarchy)
- Assertion failures
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from sentinel_dv.normalization.redaction import Redactor
from sentinel_dv.taxonomy_engine import classify_failure
from sentinel_dv.utils.bounded_text import extract_excerpt, truncate_text

_TOPOLOGY_BUCKETS = {
    "env": "envs",
    "agent": "agents",
    "scoreboard": "scoreboards",
    "scbd": "scoreboards",
    "scb": "scoreboards",
    "sequencer": "sequencers",
    "sqr": "sequencers",
    "driver": "drivers",
    "drv": "drivers",
    "monitor": "monitors",
    "mon": "monitors",
}


def _topology_bucket(segment: str) -> str | None:
    """Classify one UVM hierarchy segment."""
    leaf = segment.lower()
    if leaf in _TOPOLOGY_BUCKETS:
        return _TOPOLOGY_BUCKETS[leaf]
    for name, bucket in _TOPOLOGY_BUCKETS.items():
        if leaf.endswith(f"_{name}"):
            return bucket
    if leaf.endswith("_if") or leaf.endswith("_intf") or "interface" in leaf:
        return "interfaces"
    return None


@dataclass
class UVMMessage:
    """Parsed UVM message."""

    severity: str  # UVM_INFO, UVM_WARNING, UVM_ERROR, UVM_FATAL
    component: str
    message: str
    time_ns: int | None
    phase: str | None
    line_number: int


class UVMLogParser:
    """
    Parser for UVM simulation logs.

    Supports standard UVM report formats from major simulators:
    - Questa/ModelSim
    - VCS
    - Xcelium
    """

    # UVM count-summary lines to skip — NOT real failure events.
    # Covers two formats:
    #   VCS/Questa final tally:  "UVM_ERROR :    0"  or  "# UVM_ERROR :    0"
    #   UVM report demote/catch: "Number of demoted UVM_FATAL reports  :    0"
    #                            "Number of caught UVM_FATAL reports   :    4"
    #                            "Number of overridden UVM_ERROR reports :  2"
    UVM_COUNT_SUMMARY_PATTERN = re.compile(
        r"^#?\s*UVM_(?:INFO|WARNING|ERROR|FATAL)\s*:\s*\d+\s*$"
        r"|^#?\s*Number\s+of\s+(?:demoted|caught|overridden)\s+UVM_(?:INFO|WARNING|ERROR|FATAL)"
        r"\s+reports\s*:\s*\d+",
        re.IGNORECASE,
    )

    # UVM message pattern (generic)
    # Format: UVM_[SEVERITY] @ [TIME]: [COMPONENT] [FILE]([LINE]) [MESSAGE]
    UVM_MSG_PATTERN = re.compile(
        r"(UVM_(?:INFO|WARNING|ERROR|FATAL))"  # Severity
        r"(?:\s+@\s*(\d+(?:\.\d+)?)\s*([a-z]+))?"  # Optional: @ time units
        r"(?::\s*)?"
        r"(?:\(([^)]+)\))?"  # Optional: (component)
        r"(?:\s+([^:]+):(\d+))?"  # Optional: file:line
        r"(?:\s+@\s*(\d+))?"  # Optional: @ time (alternative format)
        r"(?::|\s+)"
        r"(.+?)$",  # Message
        re.MULTILINE | re.IGNORECASE,
    )

    # Questa/VCS specific patterns
    QUESTA_PATTERN = re.compile(
        r"#\s*(UVM_(?:INFO|WARNING|ERROR|FATAL))\s+"
        r"(?:@\s*(\d+)\s*([a-z]+)\s*)?"
        r"(?:\[([^\]]+)\]\s*)?"  # Reporter ID
        r"(?:\(([^)]+)\):\s*)?"  # Component
        r"(.+?)$",
        re.MULTILINE | re.IGNORECASE,
    )

    # UVM_ERROR file.svh(line) @ time[unit]: component [tag] msg
    # A missing unit is the simulator precision. KVIPS and the checked-in
    # benches use 1ns/1ps, so a bare number is picoseconds. Treating it as
    # femtoseconds made every timestamp 1000x too small.
    VCS_NATIVE_PATTERN = re.compile(
        r"^(UVM_(?:INFO|WARNING|ERROR|FATAL))\s+"
        r"(?:\S+\.sv[h]?\(\d+\)\s+)?"
        r"@\s*(\d+(?:\.\d+)?)[ \t]*([a-zA-Z]+)?"
        r"\s*:\s*(\S+)\s+"
        r"(.+?)$",
        re.MULTILINE,
    )

    # VCS specific patterns (file:(line) form — older VCS style)
    VCS_PATTERN = re.compile(
        r"(UVM_(?:INFO|WARNING|ERROR|FATAL))\s+"
        r"(?:@\s*(\d+)\s*([a-z]+)\s*)?"
        r"(?:\[([^\]]+)\]\s*)?"  # Reporter ID
        r"([^:]+\.sv[h]?):\((\d+)\)\s+"
        r"(?:@\s*(\d+)\s*)?"
        r"(.+?)$",
        re.MULTILINE,
    )

    # UVM_ERROR <filepath>.svh @ <time>[unit]: <component> <msg>
    VCS_JENKINS_PATTERN = re.compile(
        r"^(UVM_(?:INFO|WARNING|ERROR|FATAL))\s+"
        r"(?:\S+\.sv[h]?\s+)?"
        r"@\s*(\d+(?:\.\d+)?)[ \t]*([a-zA-Z]+)?"
        r"\s*:\s*(\S+)\s+"
        r"(.+?)$",
        re.MULTILINE,
    )

    # Phase detection
    PHASE_PATTERN = re.compile(r'(?:UVM_INFO.*)?(?:phase|Phase)\s+["\']?(\w+)["\']?', re.IGNORECASE)

    # Test name extraction — ranked from most specific to least.
    # Group 4 is a loose banner match. Cocotb prints "** TEST STATUS" before
    # "Running test", and a leftmost search would name the test STATUS.
    TEST_NAME_PATTERN = re.compile(
        r'(?:Running test|RNTST]\s+Running test)\s+["\']?(\w+)["\']?'
        r"|(?:\+test_name=)(\w+)"
        r"|(?:\+UVM_TESTNAME=)(\w+)"
        r'|(?:TEST|test_name|Starting test)[\s:]+["\']?(\w+)["\']?',
        re.IGNORECASE,
    )
    _TEST_NAME_STOPWORDS = frozenset(
        {"STATUS", "PASSED", "FAILED", "PASS", "FAIL", "RESULT", "NAME", "TEST"}
    )

    # Seed extraction patterns
    SEED_PATTERN = re.compile(
        r"(?:ntb_random_seed|test_seed)[=\s]+(\d+)" r"|(?:Simulation seed:\s*)(\d+)",
        re.IGNORECASE,
    )

    # Simulator detection
    SIMULATOR_PATTERNS: list[tuple[re.Pattern[str], str]] = [
        (re.compile(r"Chronologic VCS simulator|VCS\s+version\s+\S+", re.IGNORECASE), "vcs"),
        (re.compile(r"Questa Sim|ModelSim|vsim\s+\d", re.IGNORECASE), "questa"),
        (re.compile(r"Xcelium|xrun\s+\d|XCELIUM", re.IGNORECASE), "xcelium"),
        (re.compile(r"\bVerilator\b", re.IGNORECASE), "verilator"),
        (re.compile(r"Riviera-PRO|ALDEC|vsimsa", re.IGNORECASE), "riviera"),
    ]

    # Test status patterns — anchored to avoid false positives
    TEST_PASSED_PATTERN = re.compile(
        r"\bTEST\s+PASSED\b"
        r"|\bAll\s+tests\s+passed\b"
        r"|\bFINAL\s+RESULT\s*:\s*PASS\b"
        r"|\$finish\b.*(?:PASSED|SUCCESS)",
        re.IGNORECASE,
    )

    TEST_FAILED_PATTERN = re.compile(
        r"\bTEST\s+FAILED\b" r"|\bFINAL\s+RESULT\s*:\s*FAIL\b" r"|\bSIMULATION\s+FAILED\b",
        re.IGNORECASE,
    )
    # NOTE: UVM_FATAL is intentionally NOT in TEST_FAILED_PATTERN — it would
    # match "UVM_FATAL :    0" count-summary lines in passing logs.  Fatal
    # status is detected instead through the parsed messages list in
    # _determine_test_status().

    # Simulation completion markers — at least one must appear for a clean exit.
    # Absence means the simulation was aborted/killed before finishing.
    #   VCS:      "V C S   S i m u l a t i o n   R e p o r t" + "CPU Time:"
    #   Questa:   "$finish" or "# End of simulation"
    #   Xcelium:  "Simulation complete" or "xcelium: *E," (abnormal) or "xmsim: *F,"
    #   Generic:  "UVM TEST DONE"
    SIM_COMPLETE_PATTERN = re.compile(
        r"V\s+C\s+S\s+S\s+i\s+m\s+u\s+l\s+a\s+t\s+i\s+o\s+n\s+R\s+e\s+p\s+o\s+r\s+t"
        r"|CPU\s+Time:\s+[\d.]+\s+seconds"  # VCS report footer
        r"|#\s*End\s+of\s+simulation"  # Questa
        r"|\$finish\s*(?:called\s+at\s+time)?"  # Questa / Xcelium
        r"|Simulation\s+complete\."  # Xcelium
        r"|UVM\s+TEST\s+DONE",  # standard UVM completion
        re.IGNORECASE,
    )

    # Topology extraction
    COMPONENT_PATTERN = re.compile(r"(?:uvm_test_top|uvm_top)\.(\S+)", re.IGNORECASE)

    def __init__(self, redactor: Redactor | None = None):
        """
        Initialize UVM log parser.

        Args:
            redactor: Redactor instance for PII/credential removal
        """
        self.redactor = redactor or Redactor()

    def parse_log(self, log_path: Path) -> dict:
        """
        Parse a UVM log file.

        Args:
            log_path: Path to UVM log file

        Returns:
            Dictionary with:
                - test: TestCase or None
                - failures: List of FailureEvent
                - topology: TestTopology or None
        """
        log_path = Path(log_path)

        if not log_path.exists():
            raise FileNotFoundError(f"Log file not found: {log_path}")

        # Read log file
        with open(log_path, encoding="utf-8", errors="replace") as f:
            content = f.read()

        # Parse messages
        messages = list(self._extract_messages(content))

        # Extract failures (UVM_ERROR and UVM_FATAL)
        failures = self._extract_failures(messages, log_path)

        # Extract topology (return raw dict, IDs added during indexing)
        topology = self._extract_topology(content)

        # Extract seed and simulator
        seed = self._extract_seed(content, log_path)
        simulator = self._extract_simulator(content)
        sim_version = self._extract_sim_version(content)
        duration_ms = self._extract_duration_ms(content)
        tests = self._build_tests(
            content,
            messages,
            failures,
            log_path,
            seed=seed,
            simulator=simulator,
            sim_version=sim_version,
            duration_ms=duration_ms,
        )

        return {
            "test": tests[0] if tests else None,
            "tests": tests,
            "failures": failures,
            "topology": topology,
        }

    def _extract_messages(self, content: str) -> Iterator[UVMMessage]:
        """
        Extract all UVM messages from log content.

        Args:
            content: Log file content

        Yields:
            UVMMessage instances
        """
        lines = content.split("\n")

        for line_num, line in enumerate(lines, start=1):
            # Skip UVM count-summary lines (e.g. "UVM_ERROR :    0" at end of log).
            # These are end-of-simulation statistics, not individual failure events.
            if self.UVM_COUNT_SUMMARY_PATTERN.match(line):
                continue

            # Try VCS native format first (most common in real VCS CI logs):
            # UVM_ERROR file.svh(line) @ time: component [tag] message
            match = self.VCS_NATIVE_PATTERN.match(line)
            if match:
                severity = match.group(1).upper()
                time_str = match.group(2)
                time_unit = match.group(3) or "ps"
                component = match.group(4) or "unknown"
                message = match.group(5).strip()
                time_ns = self._parse_time(time_str, time_unit) if time_str else None
                phase = self._extract_phase(message)
                yield UVMMessage(
                    severity=severity,
                    component=component,
                    message=message,
                    time_ns=time_ns,
                    phase=phase,
                    line_number=line_num,
                )
                continue

            # Try VCS Jenkins-style (alternate real CI log format):
            # UVM_ERROR <filepath>.svh @ <time_fs>: <component>  <msg>
            match = self.VCS_JENKINS_PATTERN.match(line)
            if match:
                severity = match.group(1).upper()
                time_str = match.group(2)
                time_unit = match.group(3) or "ps"
                component = match.group(4) or "unknown"
                message = match.group(5).strip()
                time_ns = self._parse_time(time_str, time_unit) if time_str else None
                phase = self._extract_phase(message)
                yield UVMMessage(
                    severity=severity,
                    component=component,
                    message=message,
                    time_ns=time_ns,
                    phase=phase,
                    line_number=line_num,
                )
                continue

            # Try Questa pattern (# prefix)
            match = self.QUESTA_PATTERN.search(line)
            if match:
                severity = match.group(1).upper()
                time_str = match.group(2)
                time_unit = match.group(3)
                component = match.group(5) or match.group(4) or "unknown"
                message = match.group(6).strip()

                time_ns = self._parse_time(time_str, time_unit) if time_str else None
                phase = self._extract_phase(message)

                yield UVMMessage(
                    severity=severity,
                    component=component,
                    message=message,
                    time_ns=time_ns,
                    phase=phase,
                    line_number=line_num,
                )
                continue

            # Try VCS file:(line) pattern (older VCS style)
            match = self.VCS_PATTERN.search(line)
            if match:
                severity = match.group(1).upper()
                time_str = match.group(2) or match.group(7)
                time_unit = match.group(3)
                component = match.group(4) or "unknown"
                message = match.group(8).strip()

                time_ns = self._parse_time(time_str, time_unit) if time_str else None
                phase = self._extract_phase(message)

                yield UVMMessage(
                    severity=severity,
                    component=component,
                    message=message,
                    time_ns=time_ns,
                    phase=phase,
                    line_number=line_num,
                )
                continue

            # Try generic pattern (fallback)
            match = self.UVM_MSG_PATTERN.search(line)
            if match:
                severity = match.group(1).upper()
                time_str = match.group(2) or match.group(7)
                time_unit = match.group(3)
                component = match.group(4) or "unknown"
                message = match.group(8).strip()

                time_ns = self._parse_time(time_str, time_unit) if time_str else None
                phase = self._extract_phase(message)

                yield UVMMessage(
                    severity=severity,
                    component=component,
                    message=message,
                    time_ns=time_ns,
                    phase=phase,
                    line_number=line_num,
                )

    def _parse_time(self, time_str: str, unit: str | None) -> int | None:
        """
        Parse simulation time to nanoseconds.

        Args:
            time_str: Time value string
            unit: Time unit (ns, us, ms, s, ps, fs)

        Returns:
            Time in nanoseconds, or None if parsing fails
        """
        try:
            time_val = float(time_str)
        except (ValueError, TypeError):
            return None

        # Convert to nanoseconds
        if not unit:
            return int(time_val)  # Assume ns if no unit

        unit_lower = unit.lower()
        if unit_lower == "fs":
            return int(time_val / 1_000_000)
        elif unit_lower == "ps":
            return int(time_val / 1_000)
        elif unit_lower == "ns":
            return int(time_val)
        elif unit_lower in ("us", "μs"):
            return int(time_val * 1_000)
        elif unit_lower == "ms":
            return int(time_val * 1_000_000)
        elif unit_lower == "s":
            return int(time_val * 1_000_000_000)
        else:
            return int(time_val)  # Default to ns

    def _extract_phase(self, message: str) -> str | None:
        """Extract UVM phase from message."""
        match = self.PHASE_PATTERN.search(message)
        return match.group(1) if match else None

    _COCOTB_SUMMARY_ROW = re.compile(
        r"^\*\*\s+(?P<name>[A-Za-z_][\w.]*)\s+(?P<status>PASS|FAIL|SKIP|XFAIL)\b",
        re.MULTILINE,
    )
    _COCOTB_RUNNING = re.compile(
        r"\brunning\s+(?P<name>[A-Za-z_][\w.]*)\s+\((?P<index>\d+)/(?P<total>\d+)\)",
        re.IGNORECASE,
    )
    _UVM_TEST_START = re.compile(
        r"(?:\+UVM_TESTNAME=|\+test_name=)(?P<plus>\w+)"
        r"|(?:=== Running|Running test|RNTST\]\s+Running test)\s+[\"']?(?P<running>\w+)",
        re.IGNORECASE,
    )
    _SECTION_RESULT = re.compile(r"(?m)^(?P<status>PASS|FAIL):\s+\w+")

    def _build_tests(
        self,
        content: str,
        messages: list[UVMMessage],
        failures: list[dict],
        log_path: Path,
        *,
        seed: str | None,
        simulator: str | None,
        sim_version: str | None,
        duration_ms: int | None,
    ) -> list[dict]:
        """One log can run several tests. A single name keeps the whole-log result."""
        summary = [
            (match.group("name"), match.group("status").lower())
            for match in self._COCOTB_SUMMARY_ROW.finditer(content)
            if match.group("name") not in {"TEST", "TESTS"}
        ]
        running = list(self._COCOTB_RUNNING.finditer(content))
        if len(summary) >= 2 or (running and int(running[0].group("total")) >= 2):
            return self._tests_from_cocotb_log(
                content,
                messages,
                failures,
                log_path,
                summary,
                running,
                seed=seed,
                simulator=simulator,
                sim_version=sim_version,
            )

        starts = self._uvm_test_starts(content)
        if len(starts) <= 1:
            test_name = starts[0][1] if starts else self._extract_test_name(content)
            if not test_name:
                return []
            return [
                self._test_record(
                    test_name,
                    self._determine_test_status(content, messages),
                    failures,
                    log_path,
                    seed=seed,
                    simulator=simulator,
                    sim_version=sim_version,
                    duration_ms=duration_ms,
                )
            ]

        tests = []
        lines = content.splitlines()
        for index, (line_no, name) in enumerate(starts):
            end_line = starts[index + 1][0] if index + 1 < len(starts) else len(lines) + 1
            section = "\n".join(lines[line_no - 1 : end_line - 1])
            section_messages = [msg for msg in messages if line_no <= msg.line_number < end_line]
            section_failures = [
                failure
                for failure in failures
                if self._failure_line(failure) is not None
                and line_no <= self._failure_line(failure) < end_line
            ]
            tests.append(
                self._test_record(
                    name,
                    self._section_status(section, section_messages),
                    section_failures,
                    log_path,
                    seed=self._extract_seed(section, log_path) or seed,
                    simulator=simulator,
                    sim_version=sim_version,
                    duration_ms=self._extract_duration_ms(section),
                )
            )
        return tests

    def _tests_from_cocotb_log(
        self,
        content: str,
        messages: list[UVMMessage],
        failures: list[dict],
        log_path: Path,
        summary: list[tuple[str, str]],
        running: list[re.Match[str]],
        *,
        seed: str | None,
        simulator: str | None,
        sim_version: str | None,
    ) -> list[dict]:
        status_by_name = dict(summary)
        if not running:
            return [
                self._test_record(
                    name,
                    {"pass": "pass", "fail": "fail", "skip": "skipped", "xfail": "fail"}.get(
                        status, "pass"
                    ),
                    [],
                    log_path,
                    seed=seed,
                    simulator=simulator,
                    sim_version=sim_version,
                    duration_ms=None,
                )
                for name, status in summary
            ]
        lines = content.splitlines()
        spans = []
        for match in running:
            line_no = content.count("\n", 0, match.start()) + 1
            spans.append((line_no, match.group("name")))
        tests = []
        for index, (line_no, name) in enumerate(spans):
            end_line = spans[index + 1][0] if index + 1 < len(spans) else len(lines) + 1
            section_failures = [
                failure
                for failure in failures
                if self._failure_line(failure) is not None
                and line_no <= self._failure_line(failure) < end_line
            ]
            status = status_by_name.get(name)
            if status is None:
                section = "\n".join(lines[line_no - 1 : end_line - 1])
                section_messages = [
                    msg for msg in messages if line_no <= msg.line_number < end_line
                ]
                mapped = self._section_status(section, section_messages)
            else:
                mapped = {"pass": "pass", "fail": "fail", "skip": "skipped", "xfail": "fail"}.get(
                    status, "pass"
                )
            tests.append(
                self._test_record(
                    name,
                    mapped,
                    section_failures,
                    log_path,
                    seed=seed,
                    simulator=simulator,
                    sim_version=sim_version,
                    duration_ms=None,
                )
            )
        return tests

    def _uvm_test_starts(self, content: str) -> list[tuple[int, str]]:
        starts: list[tuple[int, str]] = []
        for match in self._UVM_TEST_START.finditer(content):
            name = match.group("plus") or match.group("running")
            if not name or name.upper() in self._TEST_NAME_STOPWORDS:
                continue
            line_no = content.count("\n", 0, match.start()) + 1
            if starts and starts[-1][1] == name:
                continue
            starts.append((line_no, name))
        return starts

    @staticmethod
    def _failure_line(failure: dict) -> int | None:
        evidence = failure.get("evidence") or []
        if not evidence:
            return None
        span = evidence[0].get("span") or {}
        line = span.get("start_line")
        return int(line) if line is not None else None

    def _section_status(self, section: str, messages: list[UVMMessage]) -> str:
        marker = self._SECTION_RESULT.search(section)
        if marker:
            return "fail" if marker.group("status").upper() == "FAIL" else "pass"
        if any(msg.severity in {"UVM_FATAL", "UVM_ERROR"} for msg in messages):
            return "fail"
        if self.TEST_FAILED_PATTERN.search(section):
            return "fail"
        if self.TEST_PASSED_PATTERN.search(section):
            return "pass"
        return "pass"

    def _test_record(
        self,
        name: str,
        status: str,
        failures: list[dict],
        log_path: Path,
        *,
        seed: str | None,
        simulator: str | None,
        sim_version: str | None,
        duration_ms: int | None,
    ) -> dict:
        return {
            "name": name,
            "status": status,
            "framework": "uvm",
            "duration_ms": duration_ms,
            "seed": seed,
            "simulator": simulator,
            "sim_version": sim_version,
            "failures": failures,
            "dut": None,
            "evidence": [
                {
                    "kind": "log",
                    "path": log_path.name,
                    "span": None,
                    "extract": None,
                    "hash": None,
                }
            ],
        }

    def _extract_sim_version(self, content: str) -> str | None:
        header = "\n".join(content.split("\n")[:100])
        match = re.search(r"Simulator:\s*\S+\s+(\S+)", header, re.IGNORECASE)
        if match and match.group(1).lower() not in {"version", "simulator"}:
            return match.group(1)
        return None

    def _extract_test_name(self, content: str) -> str | None:
        """Extract test name from log content, preferring the most specific patterns."""
        ranked: list[tuple[int, str]] = []
        for match in self.TEST_NAME_PATTERN.finditer(content):
            for index, group in enumerate(match.groups()):
                if group and group.upper() not in self._TEST_NAME_STOPWORDS:
                    ranked.append((index, group))
                    break
        if not ranked:
            return None
        ranked.sort(key=lambda item: item[0])
        return ranked[0][1]

    def _determine_test_status(self, content: str, messages: list[UVMMessage]) -> str:
        """
        Determine overall test status.

        Priority order (highest to lowest):
        1. FATAL messages → always fail
        2. Explicit FAIL text (FINAL RESULT: FAIL, TEST FAILED) → fail
        3. ERROR messages → fail
        4. Explicit PASS text (TEST PASSED, FINAL RESULT: PASS) → pass
        5. Default → pass

        Args:
            content: Full log content
            messages: Parsed UVM messages

        Returns:
            Status string ("pass", "fail", etc.)
        """
        # UVM_FATAL always wins
        if any(msg.severity == "UVM_FATAL" for msg in messages):
            return "fail"

        # Explicit fail markers beat everything
        if self.TEST_FAILED_PATTERN.search(content):
            return "fail"

        # UVM_ERROR → fail (unless overridden by explicit PASS)
        if any(msg.severity == "UVM_ERROR" for msg in messages):
            return "fail"

        # Explicit pass markers
        if self.TEST_PASSED_PATTERN.search(content):
            return "pass"

        # No explicit result and no errors: check if simulation even completed.
        # Logs that end with "Releasing License" but no simulation report are
        # abnormal terminations (killed, OOM, license yanked) — not a clean pass.
        if not self.SIM_COMPLETE_PATTERN.search(content):
            return "aborted"

        # Clean exit, no errors → pass
        return "pass"

    def _extract_seed(self, content: str, log_path: Path) -> str | None:
        """Extract simulation seed from log content or filename."""
        # Try from log content first (most reliable)
        m = self.SEED_PATTERN.search(content)
        if m:
            return m.group(1) or m.group(2)
        # Fall back to filename convention: test_name_SEED.log
        stem = log_path.stem  # e.g., "my_test_1234567890"
        parts = stem.rsplit("_", 1)
        if len(parts) == 2 and parts[1].isdigit() and len(parts[1]) >= 5:
            return parts[1]
        return None

    def _extract_simulator(self, content: str) -> str | None:
        """Detect simulator vendor from log header."""
        # Only scan the first 100 lines for efficiency
        header = "\n".join(content.split("\n")[:100])
        for pattern, vendor in self.SIMULATOR_PATTERNS:
            if pattern.search(header):
                return vendor
        return None

    def _extract_duration_ms(self, content: str) -> int | None:
        """Extract simulation CPU wall time in milliseconds."""
        # VCS: "CPU Time: NNN.NNN seconds"
        m = re.search(r"CPU\s+Time:\s+([\d.]+)\s+seconds", content, re.IGNORECASE)
        if m:
            return int(float(m.group(1)) * 1000)
        # Questa: "# Total simulation time: NNN ns"
        m = re.search(r"Total\s+simulation\s+time[:\s]+([\d.]+)\s+ns", content, re.IGNORECASE)
        if m:
            return int(float(m.group(1)) / 1_000_000)
        # Verilator: "$finish at 9us; walltime 0.030 s" and "cpu 0.030 s"
        m = re.search(r"walltime\s+([\d.]+)\s*s\b", content, re.IGNORECASE)
        if m:
            return int(round(float(m.group(1)) * 1000))
        m = re.search(r"\bcpu\s+([\d.]+)\s*s\b", content, re.IGNORECASE)
        if m:
            return int(round(float(m.group(1)) * 1000))
        return None

    def _extract_failures(self, messages: list[UVMMessage], log_path: Path) -> list[dict]:
        """
        Extract failure events from UVM messages.

        Args:
            messages: Parsed UVM messages
            log_path: Path to log file

        Returns:
            List of failure event dicts (IDs added during indexing)
        """
        failures = []

        for msg in messages:
            # Only extract ERROR and FATAL messages
            if msg.severity not in ("UVM_ERROR", "UVM_FATAL"):
                continue

            # Classify using taxonomy engine
            taxonomy = classify_failure(
                message=msg.message,
                severity=msg.severity,
                component=msg.component,
                phase=msg.phase,
                framework="uvm",
            )

            # Apply redaction
            summary = self.redactor.redact(truncate_text(msg.message, 200))
            message_full = self.redactor.redact(truncate_text(msg.message, 2000))

            # Create failure event dict (IDs added during indexing)
            failure = {
                "severity": taxonomy.severity,
                "category": taxonomy.category,
                "summary": summary,
                "message": message_full,
                "component": msg.component,
                "phase": msg.phase,
                "time_ns": msg.time_ns,
                "tags": taxonomy.tags,
                "evidence": [
                    {
                        "kind": "log",
                        "path": log_path.name,  # Use relative path (just filename)
                        "span": {
                            "start_line": msg.line_number,
                            "end_line": msg.line_number,
                        },
                        "extract": self.redactor.redact(
                            extract_excerpt(msg.message, max_length=500)
                        ),
                        "hash": None,
                    }
                ],
            }

            failures.append(failure)

        return failures

    def _extract_topology(self, content: str) -> dict | None:
        """
        Extract test topology from log content.

        Args:
            content: Log file content

        Returns:
            Dict representing TestTopology (test_id added during indexing)
        """
        components: set[str] = set()

        for match in self.COMPONENT_PATTERN.finditer(content):
            comp_path = match.group(1).rstrip(".,;:)]}>\"'")
            if comp_path:
                components.add(comp_path)

        if not components:
            return None

        buckets: dict[str, list[str]] = {
            "envs": [],
            "agents": [],
            "scoreboards": [],
            "sequencers": [],
            "drivers": [],
            "monitors": [],
            "interfaces": [],
        }
        for comp_path in sorted(components):
            parts = [part for part in comp_path.split(".") if part]
            for index, part in enumerate(parts):
                bucket = _topology_bucket(part)
                if bucket is None:
                    continue
                name = ".".join(parts[: index + 1])
                if name not in buckets[bucket]:
                    buckets[bucket].append(name)

        test_match = re.search(r"Running test\s+(\w+)", content)
        return {
            "uvm": {
                "test_class": test_match.group(1) if test_match else "unknown",
                "envs": buckets["envs"],
                "agents": buckets["agents"],
                "scoreboards": buckets["scoreboards"],
                "sequencers": buckets["sequencers"],
                "drivers": buckets["drivers"],
                "monitors": buckets["monitors"],
            },
            "interfaces": buckets["interfaces"],
        }
