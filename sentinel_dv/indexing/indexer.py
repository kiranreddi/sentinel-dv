"""Artifact indexing for Sentinel DV."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple, TypedDict

from sentinel_dv.adapters.assertion_reports import (
    ASSERTION_GLOBS,
    AssertionReportParser,
    canonical_assertion_name,
)
from sentinel_dv.adapters.cocotb import CocotbParser
from sentinel_dv.adapters.coverage_reports import COVERAGE_GLOBS, CoverageReportParser
from sentinel_dv.adapters.uvm_log import UVMLogParser
from sentinel_dv.adapters.vcd_summary import VcdSummaryParser
from sentinel_dv.adapters.waveform_summary import WAVEFORM_GLOBS, WaveformSummaryParser
from sentinel_dv.config import AdaptersConfig, RedactionConfig, SecurityLimits, SentinelDVConfig
from sentinel_dv.ids import (
    generate_assertion_id,
    generate_failure_id,
    generate_run_id,
    generate_signature_id,
    generate_test_id,
    generate_unknown_assertion_id,
)
from sentinel_dv.indexing.store import IndexStore
from sentinel_dv.normalization.redaction import Redactor
from sentinel_dv.utils.bounded_text import truncate_text
from sentinel_dv.utils.time import normalize_timestamp

_LOG_DATE = re.compile(r"(?m)^(?:#\s*)?Date:\s+(.+?)\s*$")
_SVA_STATUS_ALIASES = {
    "pass": "passing",
    "passed": "passing",
    "passing": "passing",
    "fail": "failing",
    "failed": "failing",
    "failing": "failing",
    "vacuous": "vacuous",
    "disabled": "disabled",
    "unknown": "unknown",
}


def _normalize_sva_status(status: object) -> str:
    """Map simulator status words onto the tool's status vocabulary."""
    return _SVA_STATUS_ALIASES.get(str(status).strip().lower(), "unknown")


class IndexStats(TypedDict):
    """Counters returned by a full artifact indexing pass."""

    artifacts: int
    runs: int
    tests: int
    failures: int
    waveforms: int
    assertions: int
    assertion_failures: int
    coverage: int
    warnings: list[str]


class ArtifactContext(NamedTuple):
    """Artifact metadata inferred from a CI filesystem path."""

    suite: str
    ci_system: str | None
    ci_build_id: str | None
    ci_job_url: str | None


class ArtifactIndexer:
    """Scan artifact roots and populate the DuckDB index."""

    def __init__(
        self,
        artifact_roots: list[str],
        db_path: Path | str,
        adapters: AdaptersConfig | None = None,
        *,
        redaction: RedactionConfig | None = None,
        security: SecurityLimits | None = None,
        config: SentinelDVConfig | None = None,
    ):
        self.artifact_roots = [Path(root).resolve() for root in artifact_roots]
        self.db_path = Path(db_path)
        if config is not None:
            self.adapters = config.adapters
            redaction = config.redaction
            security = config.security
        else:
            self.adapters = adapters or AdaptersConfig()
        self.security = security or SecurityLimits()
        redaction_cfg = redaction or RedactionConfig()
        redactor = Redactor.from_config(redaction_cfg)
        self.uvm_parser = UVMLogParser(redactor=redactor)
        self.cocotb_parser = CocotbParser(redactor=redactor)
        self.waveform_json_parser = WaveformSummaryParser()
        self.vcd_parser = VcdSummaryParser()
        self.assertion_parser = AssertionReportParser(redactor=redactor)
        self.coverage_parser = CoverageReportParser(
            max_metrics=self.security.max_coverage_metrics,
            max_bins_missed=self.security.max_bins_missed,
        )
        self._basename_index: dict[str, list[Path]] | None = None

    @staticmethod
    def _is_cocotb_junit_xml(path: Path) -> bool:
        """True for cocotb/Verilator JUnit exports (results.xml, results_*.xml, *junit*.xml)."""
        name = path.name.lower()
        if path.suffix != ".xml":
            return False
        if name in {"results.xml", "junit.xml"}:
            return True
        return "results" in name or "junit" in name

    def scan_artifacts(self) -> list[Path]:
        """Collect indexable artifact paths under configured roots."""
        logs: list[Path] = []
        xmls: list[Path] = []
        for root in self.artifact_roots:
            if not root.exists():
                continue
            logs.extend(p for p in root.rglob("*.log") if not p.is_symlink())
            xmls.extend(
                p
                for p in root.rglob("*.xml")
                if not p.is_symlink() and self._is_cocotb_junit_xml(p)
            )
        return sorted(set(logs) | set(self._dedupe_junit_xml_artifacts(xmls)))

    @staticmethod
    def _dedupe_junit_xml_artifacts(paths: list[Path]) -> list[Path]:
        """Prefer one canonical JUnit result per directory for common CI variants."""
        preference = {
            "filtered_results.xml": 0,
            "combined_results.xml": 1,
            "results.xml": 2,
        }
        grouped: dict[Path, list[Path]] = {}
        passthrough: list[Path] = []
        for path in paths:
            name = path.name.lower()
            if name in preference:
                grouped.setdefault(path.parent, []).append(path)
            else:
                passthrough.append(path)
        selected = [
            sorted(items, key=lambda item: (preference[item.name.lower()], item.name))[0]
            for items in grouped.values()
        ]
        return passthrough + selected

    def scan_waveform_artifacts(self) -> list[Path]:
        """Collect waveform summary JSON and VCD trace files."""
        found: list[Path] = []
        for root in self.artifact_roots:
            if not root.exists():
                continue
            for pattern in (*WAVEFORM_GLOBS, "*.vcd"):
                found.extend(p for p in root.rglob(pattern) if not p.is_symlink())
        return sorted(
            {
                path
                for path in found
                if self.waveform_json_parser.can_handle(path) or self.vcd_parser.can_handle(path)
            }
        )

    def index_all(self) -> IndexStats:
        """Index all discovered artifacts into the store."""
        artifacts = self.scan_artifacts()
        waveform_artifacts = (
            self.scan_waveform_artifacts() if self.adapters.waveform_summary else []
        )
        assertion_artifacts = self.scan_assertion_artifacts() if self.adapters.assertions else []
        coverage_artifacts = self.scan_coverage_artifacts() if self.adapters.coverage else []
        sva_status_artifacts = self._scan_sva_status_artifacts()
        stats: IndexStats = {
            "artifacts": len(artifacts)
            + len(waveform_artifacts)
            + len(assertion_artifacts)
            + len(coverage_artifacts)
            + len(sva_status_artifacts),
            "runs": 0,
            "tests": 0,
            "failures": 0,
            "waveforms": 0,
            "assertions": 0,
            "assertion_failures": 0,
            "coverage": 0,
            "warnings": [],
        }

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".sentinel-dv-index-", dir=self.db_path.parent) as staging:
            staged_path = Path(staging) / self.db_path.name
            self._populate_index(
                staged_path,
                stats,
                artifacts=artifacts,
                waveform_artifacts=waveform_artifacts,
                assertion_artifacts=assertion_artifacts,
                coverage_artifacts=coverage_artifacts,
                sva_status_artifacts=sva_status_artifacts,
            )
            if self.db_path.with_name(f"{self.db_path.name}.wal").exists():
                raise RuntimeError(
                    "Cannot replace the index while its DuckDB write-ahead log exists. "
                    "Close other Sentinel DV processes and recover the current index before retrying."
                )
            staged_path.replace(self.db_path)

        return stats

    def _populate_index(
        self,
        db_path: Path,
        stats: IndexStats,
        *,
        artifacts: list[Path],
        waveform_artifacts: list[Path],
        assertion_artifacts: list[Path],
        coverage_artifacts: list[Path],
        sva_status_artifacts: list[Path],
    ) -> None:
        with IndexStore(db_path) as store:
            for path in artifacts:
                if path.suffix == ".log" and self.adapters.uvm:
                    self._index_uvm_log(store, path, stats)
                elif self._is_cocotb_junit_xml(path) and self.adapters.cocotb:
                    self._index_cocotb_xml(store, path, stats)

            if self.adapters.waveform_summary:
                for path in waveform_artifacts:
                    self._index_waveform_summary(store, path, stats)

            if self.adapters.assertions:
                for path in assertion_artifacts:
                    self._index_assertion_artifact(store, path, stats)
                if self.adapters.uvm:
                    for path in artifacts:
                        if path.suffix == ".log":
                            self._index_log_assertions(store, path, stats)

            if self.adapters.coverage:
                for path in coverage_artifacts:
                    self._index_coverage_artifact(store, path, stats)

            # Index SVA run status files (assertions.sva_status + assertions.vacuity tools)
            for path in sva_status_artifacts:
                self._index_sva_status_artifact(store, path, stats)

            self._refresh_stats_from_store(store, stats)
            store.checkpoint()

    def scan_assertion_artifacts(self) -> list[Path]:
        found: list[Path] = []
        for root in self.artifact_roots:
            if not root.exists():
                continue
            for pattern in ASSERTION_GLOBS:
                found.extend(p for p in root.rglob(pattern) if not p.is_symlink())
        return sorted({p for p in found if self.assertion_parser.can_handle(p)})

    def scan_coverage_artifacts(self) -> list[Path]:
        found: list[Path] = []
        for root in self.artifact_roots:
            if not root.exists():
                continue
            for pattern in COVERAGE_GLOBS:
                found.extend(p for p in root.rglob(pattern) if not p.is_symlink())
        return sorted({p for p in found if self.coverage_parser.can_handle(p)})

    def _artifact_within_limit(self, path: Path) -> bool:
        try:
            return path.stat().st_size <= self.security.max_artifact_bytes
        except OSError:
            return False

    @staticmethod
    def _coerce_taxonomy_value(value: object, default: str) -> str:
        """Normalize taxonomy Enum/str values for DuckDB storage."""
        if value is None:
            return default
        if isinstance(value, Enum):
            return str(value.value)
        return str(value)

    def _is_cocotb_bridge_log(self, path: Path) -> bool:
        """simulator.log is the UVM bridge transcript for the cocotb results beside it."""
        if path.name != "simulator.log":
            return False
        return any(self._is_cocotb_junit_xml(item) for item in path.parent.glob("*.xml"))

    def _index_uvm_log(self, store: IndexStore, log_path: Path, stats: IndexStats) -> None:
        if not self._artifact_within_limit(log_path) or self._is_cocotb_bridge_log(log_path):
            return
        result = self.uvm_parser.parse_log(log_path)
        tests = result.get("tests") or ([result["test"]] if result.get("test") else [])
        if not tests:
            return

        rel = self._relative_path(log_path)
        ctx = self._artifact_context(log_path)
        run_id, run_id_full = generate_run_id(
            suite=ctx.suite,
            ci_system=ctx.ci_system,
            ci_build_id=ctx.ci_build_id,
            ci_job_url=ctx.ci_job_url,
            artifact_manifest=(
                None if ctx.ci_system and ctx.ci_build_id else [(rel, self._file_hash(log_path))]
            ),
        )
        status = (
            "fail" if any(test.get("status") == "fail" for test in tests) else tests[0]["status"]
        )
        created_at, chronology_source, chronology_uncertain = self._event_time(
            log_path,
            self._log_report_timestamp(log_path),
        )

        if self._upsert_run(
            store,
            run_id=run_id,
            run_id_full=run_id_full,
            suite=ctx.suite,
            created_at=created_at,
            status=status,
            ci_system=ctx.ci_system,
            ci_build_id=ctx.ci_build_id,
            ci_job_url=ctx.ci_job_url,
            chronology_source=chronology_source,
            chronology_uncertain=chronology_uncertain,
        ):
            store.insert_run(
                run_id=run_id,
                run_id_full=run_id_full,
                suite=ctx.suite,
                created_at=created_at,
                status=status,
                ci_system=ctx.ci_system,
                ci_build_id=ctx.ci_build_id,
                ci_job_url=ctx.ci_job_url,
                chronology_source=chronology_source,
                chronology_uncertain=chronology_uncertain,
            )
            stats["runs"] += 1

        for test in tests:
            test_name = test["name"]
            seed = test.get("seed")
            test_status = test.get("status") or status
            test_id, test_id_full = generate_test_id(
                run_id_full=run_id_full,
                framework="uvm",
                test_name=test_name,
                seed=seed,
            )
            store.insert_test(
                test_id=test_id,
                test_id_full=test_id_full,
                run_id=run_id,
                framework="uvm",
                name=test_name,
                status=test_status,
                created_at=created_at,
                seed=seed,
                duration_ms=test.get("duration_ms"),
                sim_vendor=test.get("simulator"),
                sim_version=test.get("sim_version"),
                dut_top=test.get("dut_top"),
            )
            stats["tests"] += 1

            if topology := result.get("topology"):
                store.insert_topology(test_id, topology)

            for failure in test.get("failures", result.get("failures", [])):
                self._index_failure(store, failure, test_id, test_id_full, run_id, stats)

    def _index_cocotb_xml(self, store: IndexStore, xml_path: Path, stats: IndexStats) -> None:
        if not self._artifact_within_limit(xml_path):
            return
        result = self.cocotb_parser.parse_junit_xml(xml_path)
        if not result.get("tests"):
            return

        rel = self._relative_path(xml_path)
        ctx = self._artifact_context(xml_path)
        run_id, run_id_full = generate_run_id(
            suite=ctx.suite,
            ci_system=ctx.ci_system,
            ci_build_id=ctx.ci_build_id,
            ci_job_url=ctx.ci_job_url,
            artifact_manifest=(
                None if ctx.ci_system and ctx.ci_build_id else [(rel, self._file_hash(xml_path))]
            ),
        )
        any_fail = any(t["status"] == "fail" for t in result["tests"])
        status = "fail" if any_fail else "pass"
        created_at, chronology_source, chronology_uncertain = self._event_time(
            xml_path,
            result.get("report_timestamp"),
        )

        if self._upsert_run(
            store,
            run_id=run_id,
            run_id_full=run_id_full,
            suite=ctx.suite,
            created_at=created_at,
            status=status,
            ci_system=ctx.ci_system,
            ci_build_id=ctx.ci_build_id,
            ci_job_url=ctx.ci_job_url,
            chronology_source=chronology_source,
            chronology_uncertain=chronology_uncertain,
        ):
            store.insert_run(
                run_id=run_id,
                run_id_full=run_id_full,
                suite=ctx.suite,
                created_at=created_at,
                status=status,
                ci_system=ctx.ci_system,
                ci_build_id=ctx.ci_build_id,
                ci_job_url=ctx.ci_job_url,
                chronology_source=chronology_source,
                chronology_uncertain=chronology_uncertain,
            )
            stats["runs"] += 1

        failures_by_attempt: dict[tuple[str | None, int | None], list[dict[str, Any]]] = {}
        for failure in result.get("failures", []):
            failure["evidence"] = self._resolve_evidence_paths(
                failure.get("evidence", []),
                source_path=xml_path,
            )
            failures_by_attempt.setdefault(
                (failure.get("test_name"), failure.get("seed")),
                [],
            ).append(failure)

        for test in result["tests"]:
            seed = test.get("seed")
            test_id, test_id_full = generate_test_id(
                run_id_full=run_id_full,
                framework="cocotb",
                test_name=test["name"],
                seed=seed,
            )
            store.insert_test(
                test_id=test_id,
                test_id_full=test_id_full,
                run_id=run_id,
                framework="cocotb",
                name=test["name"],
                status=test["status"],
                created_at=created_at,
                duration_ms=test.get("duration_ms"),
                seed=seed,
                sim_vendor=test.get("simulator"),
                sim_version=test.get("sim_version"),
                dut_top=test.get("dut_top"),
            )
            stats["tests"] += 1

            for failure in failures_by_attempt.get((test["name"], seed), []):
                self._index_failure(store, failure, test_id, test_id_full, run_id, stats)

    def _index_failure(
        self,
        store: IndexStore,
        failure: dict,
        test_id: str,
        test_id_full: str,
        run_id: str,
        stats: IndexStats,
    ) -> None:
        category = self._coerce_taxonomy_value(failure.get("category"), "unknown")
        severity = self._coerce_taxonomy_value(failure.get("severity", "error"), "error")
        summary = truncate_text(failure.get("summary", ""), 500)
        message = truncate_text(
            failure.get("message", ""),
            self.security.max_message_length,
        )
        tags = list(failure.get("tags", []))[: self.security.max_tags_per_event]
        protocol = next(
            (t for t in tags if t in {"axi4", "ahb", "apb", "pcie", "usb", "spi", "i2c"}),
            None,
        )
        failure_id, failure_id_full = generate_failure_id(
            test_id_full=test_id_full,
            severity=severity,
            category=category,
            summary=summary,
        )
        signature_id, _sig_full = generate_signature_id(
            category=category,
            summary=summary,
            protocol=protocol,
        )
        evidence_refs = self._normalize_evidence_refs(failure.get("evidence", []))
        store.insert_failure(
            failure_id=failure_id,
            failure_id_full=failure_id_full,
            test_id=test_id,
            run_id=run_id,
            severity=severity,
            category=category,
            summary=summary,
            message=message,
            tags=tags,
            time_ns=failure.get("time_ns"),
            phase=failure.get("phase"),
            component=failure.get("component"),
            signature_id=signature_id,
            evidence_refs=evidence_refs,
        )
        stats["failures"] += 1

    def _index_waveform_summary(
        self, store: IndexStore, artifact_path: Path, stats: IndexStats
    ) -> None:
        if not self._artifact_within_limit(artifact_path):
            return
        try:
            if self.vcd_parser.can_handle(artifact_path):
                parsed = self.vcd_parser.parse(artifact_path)
            else:
                parsed = self.waveform_json_parser.parse(artifact_path)
        except (OSError, ValueError, json.JSONDecodeError):
            return

        framework = parsed.get("framework")
        if isinstance(framework, str):
            framework = framework.lower()

        test = store.find_test_by_name(parsed["test_name"], framework=framework)
        if not test:
            test = store.find_test_by_name(parsed["test_name"])
        if not test:
            return

        rel = self._relative_path(artifact_path)
        store.insert_waveform_summary(
            test_id=test["test_id"],
            summary={
                **parsed,
                "evidence": {
                    "kind": "waveform_summary",
                    "path": rel,
                },
            },
            source_path=rel,
        )
        stats["waveforms"] += 1

    def _resolve_test_context(
        self, store: IndexStore, test_name: str, framework: str | None = None
    ) -> tuple[str, str, str] | None:
        """Return (test_id, run_id, test_id_full) for an indexed test name."""
        test = store.find_test_by_name(test_name, framework=framework)
        if not test:
            test = store.find_test_by_name(test_name)
        if not test:
            return None
        run = store.get_run(test["run_id"])
        if not run:
            return None
        return test["test_id"], test["run_id"], test["test_id_full"]

    def _index_assertion_artifact(self, store: IndexStore, path: Path, stats: IndexStats) -> None:
        if not self._artifact_within_limit(path):
            return
        try:
            parsed = self.assertion_parser.parse(path)
        except (OSError, ValueError, json.JSONDecodeError):
            return
        test_name = parsed.get("test_name")
        if not test_name:
            return
        ctx = self._resolve_test_context(store, test_name, framework="cocotb")
        if not ctx:
            ctx = self._resolve_test_context(store, test_name)
        if not ctx:
            return
        test_id, run_id, test_id_full = ctx
        self._persist_assertion_bundle(
            store,
            parsed,
            test_id,
            run_id,
            test_id_full,
            stats,
            source_rel=self._relative_path(path),
        )

    def _persist_assertion_bundle(
        self,
        store: IndexStore,
        parsed: dict,
        test_id: str,
        run_id: str,
        test_id_full: str,
        stats: IndexStats,
        source_rel: str = "unknown.log",
    ) -> None:
        name_to_id: dict[str, str] = {}
        for adef in parsed.get("assertions", []):
            adef_name = canonical_assertion_name(str(adef.get("name") or ""))
            if not adef_name:
                continue
            assertion_id, assertion_id_full = generate_assertion_id(
                adef_name,
                adef["scope"],
                adef["file"],
                adef["line"],
                adef.get("language", "sva"),
            )
            store.insert_assertion(
                assertion_id=assertion_id,
                assertion_id_full=assertion_id_full,
                language=adef.get("language", "sva"),
                name=adef_name,
                scope=adef["scope"],
                file=adef["file"],
                line=adef["line"],
                signals=adef.get("signals", []),
                intent_protocol=adef.get("intent_protocol"),
                intent_requirement=adef.get("intent_requirement"),
                tags=adef.get("tags", []),
            )
            name_to_id[adef_name] = assertion_id
            stats["assertions"] += 1

        for fail in parsed.get("failures", []):
            fail_name = canonical_assertion_name(str(fail.get("name") or ""))
            if not fail_name:
                continue
            failure_assertion_id = name_to_id.get(fail_name)
            if not failure_assertion_id and fail_name not in {"", "unknown"} and store._conn:
                existing = store._conn.execute(
                    "SELECT assertion_id FROM assertions WHERE name = ? LIMIT 1",
                    [fail_name],
                ).fetchone()
                if existing:
                    failure_assertion_id = existing[0]
            if not failure_assertion_id:
                failure_assertion_id, assertion_id_full = generate_unknown_assertion_id(
                    test_id_full, fail.get("message", fail_name)
                )
                store.insert_assertion(
                    assertion_id=failure_assertion_id,
                    assertion_id_full=assertion_id_full,
                    language="unknown",
                    name=f"unknown_assertion_{failure_assertion_id[2:10]}",
                    scope="synthetic",
                    file="unknown.sv",
                    line=1,
                    signals=[],
                    intent_protocol=None,
                    intent_requirement=None,
                    tags=["unknown"],
                )
                name_to_id[fail_name] = failure_assertion_id
                stats["assertions"] += 1
            store.insert_assertion_failure(
                assertion_id=failure_assertion_id,
                test_id=test_id,
                run_id=run_id,
                message=fail.get("message", ""),
                time_ns=fail.get("time_ns"),
                evidence_refs=self._normalize_evidence_refs(
                    [{"kind": "log", "path": source_rel, "extract": fail.get("message", "")}]
                ),
            )
            stats["assertion_failures"] += 1

    def _index_log_assertions(self, store: IndexStore, log_path: Path, stats: IndexStats) -> None:
        if not self._artifact_within_limit(log_path) or self._is_cocotb_bridge_log(log_path):
            return
        result = self.uvm_parser.parse_log(log_path)
        tests = result.get("tests") or []
        if len(tests) != 1:
            return
        test_name = tests[0].get("name")
        if not test_name:
            return
        parsed = self.assertion_parser.parse_log_assertions(log_path, test_name)
        if not parsed.get("failures"):
            return
        ctx = self._resolve_test_context(store, test_name, framework="uvm")
        if not ctx:
            return
        self._persist_assertion_bundle(
            store, parsed, *ctx, stats, source_rel=self._relative_path(log_path)
        )

    def _index_coverage_artifact(self, store: IndexStore, path: Path, stats: IndexStats) -> None:
        if not self._artifact_within_limit(path):
            return
        try:
            parsed = self.coverage_parser.parse(path)
        except (OSError, ValueError, json.JSONDecodeError):
            return
        test_name = parsed.get("test_name")
        test_id = None
        run_id = None
        if test_name:
            ctx = self._resolve_test_context(store, test_name, framework="cocotb")
            if not ctx:
                ctx = self._resolve_test_context(store, test_name)
            if ctx:
                test_id, run_id, _ = ctx
        if not run_id:
            rel = self._relative_path(path)
            artifact_ctx = self._artifact_context(path)
            run_id, run_id_full = generate_run_id(
                suite=artifact_ctx.suite,
                ci_system=artifact_ctx.ci_system,
                ci_build_id=artifact_ctx.ci_build_id,
                ci_job_url=artifact_ctx.ci_job_url,
                artifact_manifest=(
                    None
                    if artifact_ctx.ci_system and artifact_ctx.ci_build_id
                    else [(rel, self._file_hash(path))]
                ),
            )
            created_at, chronology_source, chronology_uncertain = self._event_time(path, None)
            if self._upsert_run(
                store,
                run_id=run_id,
                run_id_full=run_id_full,
                suite=artifact_ctx.suite,
                created_at=created_at,
                status="pass",
                ci_system=artifact_ctx.ci_system,
                ci_build_id=artifact_ctx.ci_build_id,
                ci_job_url=artifact_ctx.ci_job_url,
                chronology_source=chronology_source,
                chronology_uncertain=chronology_uncertain,
            ):
                store.insert_run(
                    run_id=run_id,
                    run_id_full=run_id_full,
                    suite=artifact_ctx.suite,
                    created_at=created_at,
                    status="pass",
                    ci_system=artifact_ctx.ci_system,
                    ci_build_id=artifact_ctx.ci_build_id,
                    ci_job_url=artifact_ctx.ci_job_url,
                    chronology_source=chronology_source,
                    chronology_uncertain=chronology_uncertain,
                )
                stats["runs"] += 1

        rel = self._relative_path(path)
        store.insert_coverage_summary(
            run_id=run_id,
            kind=parsed["kind"],
            metrics=parsed["metrics"],
            test_id=test_id,
            evidence={"kind": "coverage", "path": rel},
        )
        stats["coverage"] += 1

    # ------------------------------------------------------------------
    # SVA run status indexing (assertions.sva_status + assertions.vacuity)
    # ------------------------------------------------------------------
    _SVA_STATUS_GLOBS: tuple[str, ...] = ("*sva_status*.json", "*sva*.json")

    def _scan_sva_status_artifacts(self) -> list[Path]:
        """Collect *sva_status*.json files from all artifact roots."""
        found: set[Path] = set()
        for root in self.artifact_roots:
            if not root.exists():
                continue
            for pat in self._SVA_STATUS_GLOBS:
                for p in root.rglob(pat):
                    if not p.is_symlink() and self._is_sva_status_file(p):
                        found.add(p)
        return sorted(found)

    @staticmethod
    def _is_sva_status_file(path: Path) -> bool:
        """Return True if the file looks like an SVA status report (has sva_status list)."""
        try:
            with path.open() as fh:
                first_chars = fh.read(512)
            return '"sva_status"' in first_chars
        except OSError:
            return False

    def _index_sva_status_artifact(self, store: IndexStore, path: Path, stats: IndexStats) -> None:
        """Index a *_sva.json file into the sva_run_status table."""
        if not self._artifact_within_limit(path):
            return
        try:
            with path.open() as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return

        sva_list = data.get("sva_status", [])
        if not isinstance(sva_list, list) or not sva_list:
            return

        test_name = data.get("test_name")
        test_id = run_id = None
        if test_name:
            ctx = self._resolve_test_context(store, test_name)
            if ctx:
                test_id, run_id, _ = ctx

        for entry in sva_list:
            if not isinstance(entry, dict):
                continue
            assertion_name = canonical_assertion_name(
                str(entry.get("name") or entry.get("assertion") or "")
            )
            if not assertion_name:
                continue
            status = _normalize_sva_status(entry.get("status", "unknown"))
            attempts = int(entry.get("attempts", 0))
            failures = int(entry.get("failures", 0))
            is_vacuous = bool(entry.get("vacuous", status == "vacuous"))

            # Look up assertion_id from the assertions table. The status file
            # can use APB_SVA_P12 while the log stored APB_SVA P12.
            assertion_id = None
            if assertion_name and store._conn is not None:
                row = store._conn.execute(
                    "SELECT assertion_id FROM assertions WHERE name = ? LIMIT 1",
                    [assertion_name],
                ).fetchone()
                if row:
                    assertion_id = row[0]

            try:
                store.insert_sva_run_status(
                    assertion_id=assertion_id or "",
                    run_id=run_id or "",
                    test_id=test_id or "",
                    status="vacuous" if is_vacuous else status,
                    pass_count=max(0, attempts - failures),
                    fail_count=failures,
                    vacuous_count=1 if is_vacuous else 0,
                )
            except Exception:
                continue

    def _normalize_evidence_refs(self, refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Normalize evidence refs to bounded, relative-path-only payloads."""
        normalized: list[dict[str, Any]] = []
        max_refs = self.security.max_evidence_refs
        max_extract = self.security.max_excerpt_length
        for ref in refs[:max_refs]:
            path_value = str(ref.get("path", "")).strip().replace("\\", "/")
            if not path_value:
                continue
            p = Path(path_value)
            if p.is_absolute():
                try:
                    path_value = self._relative_path(p)
                except ValueError:
                    continue
            if path_value.startswith("/") or path_value.startswith("//"):
                continue
            if len(path_value) >= 2 and path_value[1] == ":":
                continue
            normalized_path = PurePosixPath(path_value)
            if ".." in normalized_path.parts:
                continue
            path_value = normalized_path.as_posix()
            span = ref.get("span") or {}
            item: dict[str, Any] = {
                "kind": str(ref.get("kind", "log")),
                "path": path_value,
                "span": {
                    k: span.get(k)
                    for k in ("start_line", "end_line", "start_time_ns", "end_time_ns")
                    if span.get(k) is not None
                },
                "extract": (
                    truncate_text(str(ref.get("extract", "")), max_extract)
                    if ref.get("extract")
                    else None
                ),
            }
            normalized.append(item)
        return normalized

    def _resolve_evidence_paths(
        self,
        refs: list[dict[str, Any]],
        *,
        source_path: Path,
    ) -> list[dict[str, Any]]:
        """Map JUnit artifact pointers to bounded local evidence paths when possible."""
        source_rel = self._relative_path(source_path)
        resolved: list[dict[str, Any]] = []
        for ref in refs:
            item = dict(ref)
            path_value = str(item.get("path", "")).strip()
            if not path_value or path_value == source_path.name:
                item["path"] = source_rel
                resolved.append(item)
                continue

            candidate = Path(path_value)
            if candidate.is_absolute():
                matched = self._find_artifact_by_basename(candidate.name, near=source_path)
                item["path"] = (
                    self._relative_path(matched)
                    if matched is not None
                    else f"external_artifacts/{candidate.name}"
                )
                resolved.append(item)
                continue

            sibling = (source_path.parent / candidate).resolve()
            if sibling.exists() and sibling.is_file() and not sibling.is_symlink():
                item["path"] = self._relative_path(sibling)
            resolved.append(item)
        return resolved

    def _find_artifact_by_basename(self, basename: str, *, near: Path) -> Path | None:
        """Find a copied artifact with the same basename, preferring paths near source."""
        if not basename:
            return None
        if self._basename_index is None:
            index: dict[str, list[Path]] = {}
            for root in self.artifact_roots:
                if not root.exists():
                    continue
                for path in root.rglob(basename):
                    if path.is_file() and not path.is_symlink():
                        index.setdefault(path.name, []).append(path)
            self._basename_index = index
        matches = self._basename_index.get(basename, [])
        if not matches:
            return None
        near_parts = set(self._relative_path(near).split("/"))
        return max(
            matches,
            key=lambda path: len(near_parts & set(self._relative_path(path).split("/"))),
        )

    def _upsert_run(
        self,
        store: IndexStore,
        *,
        run_id: str,
        run_id_full: str,
        suite: str,
        created_at: str,
        status: str,
        ci_system: str | None,
        ci_build_id: str | None,
        ci_job_url: str | None,
        chronology_source: str = "index_time",
        chronology_uncertain: bool = True,
    ) -> bool:
        """Return True for a new run; preserve fail status for existing runs."""
        existing = store.get_run(run_id)
        if not existing:
            return True
        merged_status = "fail" if status == "fail" or existing.get("status") == "fail" else status
        kept_created_at = str(existing.get("created_at") or created_at)
        kept_source = str(existing.get("chronology_source") or chronology_source)
        kept_uncertain = bool(existing.get("chronology_uncertain", chronology_uncertain))
        if chronology_uncertain and not kept_uncertain:
            created_at = kept_created_at
            chronology_source = kept_source
            chronology_uncertain = False
        elif chronology_uncertain and kept_uncertain:
            created_at = min(kept_created_at, created_at)
        store.insert_run(
            run_id=run_id,
            run_id_full=run_id_full,
            suite=suite,
            created_at=created_at,
            status=merged_status,
            ci_system=ci_system or existing.get("ci_system"),
            ci_build_id=ci_build_id or existing.get("ci_build_id"),
            ci_job_url=ci_job_url or existing.get("ci_job_url"),
            chronology_source=chronology_source,
            chronology_uncertain=chronology_uncertain,
        )
        return False

    def _event_time(self, path: Path, report_timestamp: str | None) -> tuple[str, str, bool]:
        """Prefer a report timestamp, then artifact mtime, and mark guesses uncertain."""
        normalized = normalize_timestamp(report_timestamp)
        if normalized:
            return normalized, "report", False
        try:
            created_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
            created_at = created_at.replace("+00:00", "Z")
        except OSError:
            created_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            return created_at, "index_time", True
        return created_at, "artifact_mtime", True

    @staticmethod
    def _log_report_timestamp(path: Path) -> str | None:
        """Read a simulator Date header from the start of a UVM log."""
        try:
            with path.open("rb") as handle:
                header = handle.read(262144).decode("utf-8", errors="ignore")
        except OSError:
            return None
        match = _LOG_DATE.search(header)
        return match.group(1).strip() if match else None

    def _artifact_context(self, path: Path) -> ArtifactContext:
        """Infer stable suite and CI metadata from common Jenkins artifact paths."""
        rel = self._relative_path(path)
        parts = list(PurePosixPath(rel).parts)
        abs_parts = list(path.resolve().parts)
        marker_idx: int | None = None
        for marker in ("artifacts_jks02", "artifacts"):
            if marker in parts:
                marker_idx = parts.index(marker)
                break
            if marker in abs_parts:
                marker_idx = abs_parts.index(marker)
                parts = abs_parts
                break

        if marker_idx is not None and len(parts) > marker_idx + 2:
            job = parts[marker_idx + 1]
            build = parts[marker_idx + 2]
            if re.fullmatch(r"\d+", build):
                return ArtifactContext(
                    suite=job,
                    ci_system="jenkins",
                    ci_build_id=build,
                    ci_job_url=f"jenkins://{job}/{build}",
                )

        return ArtifactContext(
            suite=path.parent.name or "artifact",
            ci_system=None,
            ci_build_id=None,
            ci_job_url=None,
        )

    @staticmethod
    def _refresh_stats_from_store(store: IndexStore, stats: IndexStats) -> None:
        """Replace insert-attempt counters with persisted row counts."""
        stats["runs"] = store.count_runs()
        stats["tests"] = store.count_tests()
        stats["failures"] = store.count_failures()
        if store._conn:
            row = store._conn.execute("SELECT COUNT(*) FROM coverage_summaries").fetchone()
            stats["coverage"] = int(row[0]) if row else 0
            row = store._conn.execute("SELECT COUNT(*) FROM assertions").fetchone()
            stats["assertions"] = int(row[0]) if row else 0
            row = store._conn.execute("SELECT COUNT(*) FROM assertion_failures").fetchone()
            stats["assertion_failures"] = int(row[0]) if row else 0
            row = store._conn.execute("SELECT COUNT(*) FROM waveform_summaries").fetchone()
            stats["waveforms"] = int(row[0]) if row else 0

    def _relative_path(self, path: Path) -> str:
        for root in self.artifact_roots:
            try:
                return str(path.resolve().relative_to(root))
            except ValueError:
                continue
        return path.name

    @staticmethod
    def _file_hash(path: Path) -> str:
        import hashlib

        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
