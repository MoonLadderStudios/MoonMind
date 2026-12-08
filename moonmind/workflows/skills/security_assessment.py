"""Native assessment tool on the existing scheduled Skill/artifact path."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Mapping

from pydantic import ValidationError
from temporalio import activity

from moonmind.security.application_access import (
    ApplicationAccessReport,
    ApplicationAccessSpec,
    verify_report_evidence,
)
from moonmind.security.assessments import (
    MAX_RETAINED_REPORT_BYTES,
    AdvisoryFeed,
    AssessmentRequest,
    Comparison,
    ControlAssessment,
    ControlAssessmentPlan,
    Coverage,
    CoverageWindow,
    Finding,
    Inventory,
    Observation,
    ProductBaseline,
    SecurityReview,
    TriageDecision,
    compare_observations,
    content_key,
)
from moonmind.security.cloud_assessments import (
    CloudAssessmentSummary,
    review_cloud_mappings,
)
from moonmind.security.dns_assessments import (
    DNSAssessmentSummary,
    build_dns_query_plan,
    summarize_dns_assessment,
)
from moonmind.security.frameworks import PACK_EDITION_PATTERN, PACK_IDENTIFIER_PATTERN
from moonmind.security.game_math import GameMathAssessment
from moonmind.security.github_alerts import alert_observation, correlate_alerts
from moonmind.security.endpoint_assessments import EndpointAssessmentSummary
from moonmind.security.endpoint_assessments import (
    verify_summary as verify_endpoint_summary,
)
from moonmind.security.image_assessments import ImageAssessmentSummary
from moonmind.security.network_configs import PROVENANCE as NETWORK_PROVENANCE
from moonmind.security.network_configs import (
    NetworkConfigSummary,
    compare_with_inventory,
    report_files,
    review_locator_errors,
    verify_retained_summary,
)
from moonmind.security.passive_repo_scan import (
    PASSIVE_SCAN_TOOL_REF,
    parse_scan_report_json,
)
from moonmind.security.repository_scanners import ScannerSummary, default_rule_ids
from moonmind.security.rgs_assessment import RgsAssessment
from moonmind.security.rng_assessment import RngAssessment
from moonmind.security.service_inventory import (
    ServiceInventorySummary,
    build_service_inventory_plan,
    service_inventory_pinned_identities,
    summarize_service_inventory,
    validate_service_inventory_receipt,
)
from moonmind.security.tls_assessments import (
    TLSAssessment,
    TLSAssessmentSummary,
    summarize_tls_assessment,
)
from moonmind.security.web_assessments import WebAssessmentSummary
from moonmind.utils.logging import (
    EVIDENCE_TRANSFORMATION_VERSION,
    redact_sensitive_text,
)
from moonmind.workflows.skills.tool_plan_contracts import ToolFailure, ToolResult
from moonmind.workflows.temporal.artifacts import (
    ARTIFACT_ID_PATTERN,
    ArtifactAccessContext,
    ArtifactDependency,
    TemporalArtifactAuthorizationError,
    TemporalArtifactError,
    TemporalArtifactNotFoundError,
    TemporalArtifactStateError,
    TemporalArtifactStorageAccessError,
    TemporalArtifactUnavailableError,
    TemporalArtifactValidationError,
)
from moonmind.workflows.temporal.report_artifacts import build_report_bundle_result

TOOL_NAME = "security.assess"
_MAX_INPUT_BYTES = MAX_RETAINED_REPORT_BYTES
# Retaining a comparison keeps its baseline's exact bytes, not the baseline's
# own lineage: evidence a comparison still cites is sealed directly, so every
# recurring occurrence does not retain all earlier history.
BASELINE_ROLE = "security.baseline"
# A plan run cites the retained plan's exact bytes; the plan's own closure
# (packs, planning context) stays with the planning run that sealed it.
CITED_PLAN_ROLE = "security.plan-run.plan"
# Tool selections whose work identity is reproducible from a scan's own record;
# a live GitHub import also hashes its admitted request, which is not recorded.
_RECORDED_TOOLS = (
    (),
    ("inventory-feed",),
    ("retained-report",),
    ("inventory-feed", "retained-report"),
    ("retained-report", "inventory-feed"),
)


def _check_cancelled() -> None:
    if activity.in_activity() and activity.is_cancelled():
        raise asyncio.CancelledError()


def _feed_intelligence(execution, *, vulnerabilities=None) -> dict[str, str]:
    """Scanner version and the vulnerability/check data snapshot it read."""
    from moonmind.security.exploitation_data import SOURCES
    from moonmind.security.scanner_feeds import component_state

    values = {}
    feed = execution.feed if execution else None
    snapshot = feed.snapshot if feed else None
    if execution:
        values["version"] = execution.version or "unavailable"
        if snapshot:
            values["feedSnapshot"] = snapshot.snapshot_id
        elif execution.database_digest:
            values["database"] = execution.database_digest
    if vulnerabilities is None:
        return values
    for name in SOURCES:
        state = component_state(feed, name) if vulnerabilities else "not requested"
        record = snapshot.components.get(name) if snapshot and vulnerabilities else None
        values[name] = record.content_digest if record else state
        values[name + "Status"] = (
            f"{state} ({record.updated_at.date()})"
            if record and record.updated_at
            else state
        )
    return values


def _prioritize(findings, execution):
    from moonmind.security.exploitation_data import CVE, VulnerabilityPriority

    feed = execution.feed if execution else None
    result = []
    for finding in findings:
        # Older native summaries have no vulnerability marker. An explicit CVE
        # still identifies a Trivy vulnerability in those retained reports.
        if finding.tool == "trivy" and (
            finding.priority is not None or CVE.fullmatch(finding.rule_id)
        ):
            priority = (
                feed.matches.get(finding.rule_id) if feed and feed.snapshot else None
            )
            finding = finding.model_copy(
                update={"priority": priority or VulnerabilityPriority()}
            )
        result.append(finding)
    return result


def observe_inventory(
    request: AssessmentRequest, inventory: Inventory, feed: AdvisoryFeed
) -> Observation:
    """Match explicit affected versions in an admitted feed; never infer ranges."""
    if not request.scope.equivalent(inventory.scope):
        raise ValueError("inventory scope differs from admitted assessment scope")
    if any(
        component.asset not in request.scope.assets
        for component in inventory.components
    ):
        raise ValueError("inventory component outside admitted scope")
    findings = []
    rules_by_component = {}
    for rule in feed.rules:
        for version in rule.affected_versions:
            rules_by_component.setdefault((rule.purl, version), []).append(rule)
    for index, component in enumerate(inventory.components):
        if index % 32 == 0:
            _check_cancelled()
        for rule in rules_by_component.get((component.purl, component.version), ()):
            if len(findings) >= 4096:
                raise ValueError("assessment finding bound exceeded")
            findings.append(
                Finding(
                    source=feed.source,
                    tool="inventory-feed",
                    rule_id=rule.id,
                    asset=component.asset,
                    native_id=f"{component.purl}@{component.version}",
                    evidence_refs=[request.inventory_ref, request.feed_ref],
                )
            )
    # Duplicate inventory entries refer to the same native fact.
    findings = list({row.finding_id: row for row in findings}.values())
    assets = sorted(
        set(inventory.scope.assets)
        if inventory.status == "complete"
        else {component.asset for component in inventory.components}
    )
    return Observation(
        scope=request.scope,
        observed_at=max(inventory.observed_at, feed.observed_at),
        expires_at=min(inventory.expires_at, feed.expires_at),
        findings=findings,
        coverage=[
            Coverage(
                source=feed.source,
                tool="inventory-feed",
                evidence_method="deterministic_check",
                assets=assets,
                rule_ids=[rule.id for rule in feed.rules],
                status=inventory.status,
                config_ref=inventory.config_ref,
                intelligence={"feedRevision": feed.revision},
            )
        ],
        coverage_windows=[
            CoverageWindow(
                observed_at=inventory.observed_at,
                expires_at=min(inventory.expires_at, feed.expires_at),
                valid_from=max(inventory.observed_at, feed.observed_at),
            )
        ],
        provenance={
            "inventory": request.inventory_ref,
            "feed": request.feed_ref,
            "feedRevision": feed.revision,
        },
    )


def _passive_observation(
    request: AssessmentRequest, ref: str, body: bytes, created_at: datetime
) -> Observation:
    native = parse_scan_report_json(body)
    if native.tool_ref != PASSIVE_SCAN_TOOL_REF:
        raise ValueError("unsupported native security report")
    # Scope assets are snapshot-relative file paths. Native categories name the
    # maintained scanner's rule families; the location and redacted native
    # evidence distinguish instances within each family, without secret values.
    findings = []
    for item in native.findings:
        location = item.location.removeprefix("scan:")
        asset = (
            location.rsplit(":", 1)[0]
            if location.rsplit(":", 1)[-1].isdigit()
            else location
        )
        if asset not in request.scope.assets:
            raise ValueError("native finding outside admitted file scope")
        findings.append(
            Finding(
                source=native.tool_ref,
                tool=native.tool_ref,
                rule_id=item.category,
                asset=asset,
                native_id=content_key(
                    [item.location, item.category, item.redacted_preview]
                ),
                evidence_refs=[ref],
            )
        )
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=list({finding.finding_id: finding for finding in findings}.values()),
        coverage=[
            Coverage(
                source=native.tool_ref,
                tool=native.tool_ref,
                evidence_method="deterministic_check",
                assets=[
                    path
                    for path in native.covered_files
                    if path in request.scope.assets
                ],
                rule_ids=["credential", "private_key", "authorization", "token"],
                config_ref=content_key(native.to_payload()["config"]),
                status="partial" if native.verdict == "incomplete" else "complete",
                intelligence={"rules": content_key(native.to_payload()["config"])},
            )
        ],
        provenance={
            "nativeReport": ref,
            "snapshotDigest": native.input_digest or "unavailable",
            "feed": "offline-regex",
        },
    )


def _scanner_observation(
    request, summary: ScannerSummary, ref: str, created_at: datetime
):
    """Retained native facts compose with inventory/passive reports without an LLM."""
    admission = summary.admission
    modes = {"history", "worktree"} if summary.scanner == "gitleaks" else {"scan"}
    if set(summary.results) != modes:
        raise ValueError("scanner operation coverage is missing")
    if admission is not None:
        if summary.scanner != admission.scanner:
            raise ValueError("scanner identity differs from admission")
        if set(admission.exclusions) != set(request.scope.exclusions):
            raise ValueError("scanner exclusions differ from admitted assessment")
        if (
            admission.allow_inline_suppressions
            and "inline-suppressions" not in request.scope.repository_exceptions
        ):
            raise ValueError("scanner suppressions differ from admitted assessment")
    findings = [finding for row in summary.results.values() for finding in row.findings]
    if any(
        not set(f.evidence_refs) <= set(summary.native_refs.values()) for f in findings
    ):
        raise ValueError("finding evidence differs from retained native records")
    if any(f.asset not in request.scope.assets for f in findings):
        raise ValueError("scanner finding outside admitted assessment scope")
    findings = list({f.finding_id: f for f in findings}.values())
    truncated = len(findings) > 4096
    complete = (
        admission is not None
        and not truncated
        and summary.coverage == "complete"
        and not summary.limitations
        and summary.execution is not None
        and not summary.execution.limitations
        and set(summary.native_refs) == modes
        and all(
            r.coverage == "complete"
            and r.execution == "succeeded"
            and not r.limitations
            for r in summary.results.values()
        )
    )
    # Snapshot inventory is not evidence that Opengrep or Trivy examined a file.
    # Gitleaks' explicit directory invocation covers the bounded staged inputs;
    # its native finding list has no separate scanned-file inventory.
    assets = sorted(
        (
            set(summary.execution.assets if summary.execution else [])
            | {f.asset for f in findings}
        )
        if summary.scanner == "gitleaks"
        else {
            asset for row in summary.results.values() for asset in row.examined_assets
        }
    )
    if not assets:
        complete = False
    config = (
        admission.model_dump(mode="json", exclude={"output_directory"})
        if admission
        else None
    )
    feed = summary.execution.feed if summary.execution else None
    if (
        config
        and feed
        and feed.snapshot
        and feed.snapshot.trivy_digest
        and config["database_digest"]
    ):
        config["database_digest"] = feed.snapshot.trivy_digest
    vulnerabilities = None
    if summary.scanner == "trivy":
        vulnerabilities = admission is not None and "vuln" in admission.trivy_scanners
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=_prioritize(findings[:4096], summary.execution),
        coverage=[
            Coverage(
                source="repository",
                tool=summary.scanner,
                # Only a complete run of the admitted configuration, with every
                # native report retained, is an executed check; others stay
                # unclassified, like incomplete Prowler collections.
                evidence_method="deterministic_check" if complete else "unclassified",
                assets=[a for a in assets if a in request.scope.assets],
                # Rules of MoonMind's installed default Opengrep files can be
                # selected one by one; other configurations stay all-rules only.
                rule_ids=(
                    default_rule_ids(
                        (
                            admission.rules
                            if admission.rules is not None
                            # Omitted rules are the image defaults the runner
                            # resolved and verified by digest.
                            else summary.execution and summary.execution.effective_rules
                        ),
                        findings,
                    )
                    if admission is not None and summary.scanner == "opengrep"
                    else []
                ),
                all_rules=admission is not None,
                config_ref=content_key(
                    [
                        config,
                        (
                            summary.execution.version
                            if summary.execution
                            else "unavailable"
                        ),
                    ]
                ),
                status="complete" if complete else "partial",
                intelligence=_feed_intelligence(
                    summary.execution, vulnerabilities=vulnerabilities
                ),
            )
        ],
        provenance={
            **(
                {"findingLimit": "combined_finding_bound_exceeded"} if truncated else {}
            ),
            "scannerSummary": ref,
            "nativeReports": content_key(summary.native_refs),
            "scannerImage": (
                summary.execution.source_image
                if summary.execution and summary.execution.source_image
                else "unavailable"
            ),
            # Full licenses, notices and source URLs remain in the retained
            # summary; identify that exact rule corpus in composed reports.
            "scannerRules": content_key(
                [
                    r.model_dump(mode="json", by_alias=True)
                    for r in admission.rules or []
                ]
                if admission
                else []
            ),
            "scannerVersion": (
                summary.execution.version if summary.execution else "unavailable"
            ),
            "inputDigest": (
                summary.execution.input_digest if summary.execution else "unavailable"
            ),
        },
    )


def _admitted_input_names(request, summary: ImageAssessmentSummary) -> dict[str, str]:
    """The scope's name for an archive or SBOM subject, when it names the input.

    Such a subject is exactly the bytes of the job's one input artifact,
    identified by digest. A saved environment and a security plan admit that
    artifact by reference, so its findings belong to that reference.
    """
    subject, artifact = summary.subject, summary.admission.input_artifact_ref
    if (
        subject is None
        or artifact is None
        or subject.kind != summary.admission.target
        or subject.asset in request.scope.assets
        or artifact not in request.scope.assets
    ):
        return {}
    return {subject.asset: artifact}


def _image_observation(
    request, summary: ImageAssessmentSummary, ref: str, created_at: datetime
) -> Observation:
    """Image and SBOM matches are reported as target coverage, apart from source."""
    result, subject, execution = summary.result, summary.subject, summary.execution
    if result is None or summary.admission.operation == "sbom-generate":
        raise ValueError("SBOM generation is inventory, not a vulnerability result")
    names = _admitted_input_names(request, summary)
    findings = [
        f.model_copy(update={"asset": names[f.asset]}) if f.asset in names else f
        for f in result.findings
    ]
    if any(not set(f.evidence_refs) <= {summary.native_ref} for f in findings):
        raise ValueError("finding evidence differs from retained native records")
    if any(f.asset not in request.scope.assets for f in findings):
        raise ValueError("image finding outside admitted assessment scope")
    complete = (
        summary.coverage == "complete"
        and not summary.limitations
        and execution is not None
        and not execution.limitations
        and execution.state == "succeeded"
        and subject is not None
        and result.coverage == "complete"
        and result.execution == "succeeded"
        and subject.asset in result.examined_assets
    )
    assets = [
        names.get(a, a)
        for a in result.examined_assets
        if names.get(a, a) in request.scope.assets
    ]
    version = execution.version if execution else "unavailable"
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=_prioritize(findings, execution),
        coverage=[
            Coverage(
                source="image",
                tool="trivy",
                evidence_method=(
                    "deterministic_check" if complete and assets else "unclassified"
                ),
                assets=assets,
                rule_ids=[],
                all_rules=execution is not None,
                # Feed snapshots are recorded below, not part of comparability:
                # reassessment compares one inventory across vulnerability data.
                config_ref=content_key(["image-vulnerabilities", version]),
                status="complete" if complete and assets else "partial",
                intelligence=_feed_intelligence(execution, vulnerabilities=True),
            )
        ],
        provenance={
            "imageSummary": ref,
            "imageSubject": subject.asset if subject else "unavailable",
            "imageNativeReport": summary.native_ref or "unavailable",
            "imageFeedSnapshot": (execution.database_digest if execution else None)
            or "unavailable",
            "imageScannerVersion": version,
        },
    )


#: Endpoint limitations confined to the rules they name; others reach every rule.
_ENDPOINT_RULE_LIMITATIONS = frozenset(
    {
        "rule_check_errors",
        "required_rules_not_evaluated",
        "results_include_remediation",
        "content_digest_not_recorded",
    }
)


def _endpoint_observation(
    request, summary: EndpointAssessmentSummary, ref: str, created_at: datetime
) -> Observation:
    """OpenSCAP rule results as deterministic coverage of one admitted endpoint.

    Pass and fail cover their rules. Errors, unknown results and required rules
    that were not evaluated are partial coverage of those rules, so the run is
    never clean; other coverage states cover nothing. Content, profile and
    tailoring identity are intelligence, so a changed profile or content
    release explains a changed result without implying a changed endpoint.
    """
    admission, subject, content = summary.admission, summary.subject, summary.content
    asset = admission.asset
    if asset not in request.scope.assets or asset in request.scope.exclusions:
        raise ValueError("endpoint outside admitted assessment scope")
    if summary.native_ref is None or subject is None or content is None:
        raise ValueError("endpoint summary lacks retained results or identity")
    findings = [
        Finding(
            source="endpoint",
            tool="openscap",
            rule_id=rule.rule_id,
            asset=asset,
            # One finding per rule on the endpoint, so reassessment compares it.
            native_id=rule.rule_id,
            severity=rule.severity,
            evidence_refs=[summary.native_ref],
        )
        for rule in summary.rules
        if rule.state == "failed"
    ]
    conclusive = [r.rule_id for r in summary.rules if r.state != "not_assessed"]
    incomplete = sorted(
        {
            r.rule_id
            for r in summary.rules
            if r.result in {"error", "unknown", "fixed"}
        }
        | (set(admission.rule_ids) - set(conclusive))
    )
    run_limits = set(summary.limitations) - _ENDPOINT_RULE_LIMITATIONS
    intelligence = {
        "version": (summary.execution.version if summary.execution else None)
        or "unavailable",
        "benchmark": content.benchmark_id,
        "benchmarkVersion": content.benchmark_version or "unrecorded",
        "profile": content.profile_id or "default",
        "content": content.content_digest or "not_recorded",
        "contentRelease": content.content_release or "not_recorded",
        "tailoring": content.tailoring.digest or content.tailoring.state,
        "origin": subject.observation,
    }
    # Absence compares only under the same profile, tailoring and origin.
    config_ref = content_key(
        [
            "endpoint",
            "openscap",
            subject.observation,
            content.profile_id,
            content.tailoring.digest or content.tailoring.state,
        ]
    )
    coverage = [
        Coverage(
            source="endpoint",
            tool="openscap",
            assets=[asset],
            rule_ids=conclusive[:4096],
            all_rules=False,
            config_ref=config_ref,
            status=(
                "complete" if not run_limits and len(conclusive) <= 4096 else "partial"
            ),
            evidence_method="deterministic_check",
            intelligence=intelligence,
        )
    ]
    if incomplete:
        coverage.append(
            Coverage(
                source="endpoint",
                tool="openscap",
                assets=[asset],
                rule_ids=incomplete[:4096],
                all_rules=False,
                config_ref=config_ref,
                status="partial",
                evidence_method="deterministic_check",
                intelligence=intelligence,
            )
        )
    observed_at = summary.observed_at or created_at
    return Observation(
        scope=request.scope,
        observed_at=observed_at,
        expires_at=observed_at + timedelta(days=1),
        findings=findings,
        coverage=coverage,
        provenance={
            "endpointSummary": ref,
            "endpointNativeResults": summary.native_ref,
            "endpointSubject": subject.identity,
            "endpointObservation": subject.observation,
            "endpointStatement": subject.statement,
            "endpointContent": " ".join(
                part
                for part in (
                    content.benchmark_id,
                    content.benchmark_version,
                    content.profile_id,
                )
                if part
            ),
            **(
                {"endpointAlignedWith": content.aligned_with}
                if content.aligned_with
                else {}
            ),
        },
    )


def _verify_service_inventory_report(summary, native_body, attestation_body):
    """Recompute all coverage from retained bytes authorized by the artifact owner."""
    from moonmind.security.egress_conformance_evidence import (
        parse_and_verify_conformance_evidence,
    )

    plan = build_service_inventory_plan(
        summary.native_network, summary.service_inventory
    )
    pins = ()
    receipt_mismatch = False
    native = json.loads(native_body) if native_body is not None else None
    if attestation_body is not None:
        try:
            attestation = parse_and_verify_conformance_evidence(
                attestation_body, location="service-inventory-attestation"
            )
        except RuntimeError as exc:
            raise ValueError(
                "Service inventory attestation failed verification"
            ) from exc
        if (
            attestation.get("serviceInventoryPlanKey") != plan.plan_key
            or attestation.get("containerJobState") != summary.job_state
        ):
            raise ValueError(
                "Service inventory attestation differs from admitted plan or job"
            )
        try:
            pins = service_inventory_pinned_identities(plan, attestation)
        except (ValueError, TypeError, KeyError):
            pins = ()
        if pins and native:
            try:
                validate_service_inventory_receipt(plan, native, attestation)
            except (ValueError, TypeError, KeyError):
                receipt_mismatch = True
    normalized = summarize_service_inventory(
        plan,
        native,
        summary.evidence_ref,
        pinned_identities=pins,
        attestation_ref=summary.attestation_ref,
        job_state=summary.job_state,
        native_receipt_mismatch=receipt_mismatch,
    )
    if normalized != summary:
        raise ValueError("Service inventory summary differs from retained evidence")
    return normalized


def _service_inventory_observation(request, summary, ref, created_at):
    """Open TCP services are informational exposure observations, not vulnerabilities."""
    assets = [f"tcp://{endpoint.authority}" for endpoint in summary.endpoints]
    if set(assets) - set(request.scope.assets) or set(assets) & set(
        request.scope.exclusions
    ):
        raise ValueError(
            "Service inventory endpoints outside admitted assessment scope"
        )
    if summary.started_at is not None:
        created_at = summary.started_at
    rule = "informational-open-tcp-service"
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=[
            Finding(
                source="service-inventory",
                tool="tcp-connect",
                rule_id=rule,
                asset=f"tcp://{endpoint.authority}",
                native_id=endpoint.authority,
                evidence_refs=[summary.evidence_ref],
            )
            for endpoint in summary.endpoints
            if endpoint.reachability == "open" and summary.evidence_ref != "unavailable"
        ],
        coverage=[
            Coverage(
                source="service-inventory",
                tool="tcp-connect",
                assets=assets,
                rule_ids=[rule],
                all_rules=False,
                config_ref=summary.comparison_key or summary.plan_key,
                status="complete" if summary.status == "complete" else "partial",
                evidence_method="deterministic_check",
            )
        ],
        provenance={
            "serviceInventorySummary": ref,
            "serviceInventoryNativeReport": summary.evidence_ref,
            "serviceInventoryAttestation": summary.attestation_ref or "unavailable",
            "serviceInventoryInterpretation": summary.interpretation,
        },
    )


def _network_config_observation(request, summary: NetworkConfigSummary, ref: str):
    """Analyzer checks of each export, observed as of its export time.

    Coverage of an export ages out with its stated export time, not the time
    MoonMind analyzed it, so stale exports follow the freshness rules.
    """
    devices = [row for row in summary.files if row.kind == "device_config"]
    assets = {row.artifact_ref for row in devices}
    if assets - set(request.scope.assets) or assets & set(request.scope.exclusions):
        raise ValueError("Network exports outside admitted assessment scope")
    refs = {row.file_name: row.sanitized_ref for row in summary.files}
    findings = [
        Finding(
            source="network-config",
            tool="batfish",
            rule_id=item.rule_id,
            asset=item.artifact_ref,
            native_id=item.native_id,
            evidence_refs=[
                ref
                for ref in (summary.native_ref, refs.get(item.file))
                if ref and ref != "unavailable"
            ],
        )
        for item in summary.findings
    ]
    coverage, windows = [], []
    for row in devices:
        analyzed = row.coverage != "not_analyzed" and summary.status != "failed"
        coverage.append(
            Coverage(
                source="network-config",
                tool="batfish",
                assets=[row.artifact_ref],
                rule_ids=list(summary.checks),
                all_rules=False,
                config_ref=summary.comparison_key,
                status=(
                    "complete"
                    if analyzed and row.coverage == "complete"
                    else "partial" if analyzed else "unsupported"
                ),
                evidence_method="deterministic_check",
                intelligence={"analyzer": summary.analyzer.get("version", "unknown")},
            )
        )
        windows.append(
            CoverageWindow(observed_at=row.exported_at, expires_at=row.expires_at)
        )
    if not coverage:
        raise ValueError("Network summary analyzed no device configuration export")
    return Observation(
        scope=request.scope,
        observed_at=min(window.observed_at for window in windows),
        expires_at=min(window.expires_at for window in windows),
        coverage=coverage,
        coverage_windows=windows,
        findings=findings,
        provenance={
            "networkConfigSummary": ref,
            "networkConfigNativeReport": summary.native_ref,
            "networkConfigProvenance": NETWORK_PROVENANCE,
            "networkConfigInterpretation": summary.interpretation,
        },
    )


def _compose_network_evidence(network_entries, inventories, observations) -> None:
    """Show where admitted inventories contradict exported rules.

    A contradicted export's checks become partial coverage, so requirements
    that rely on them stay inconclusive rather than passing on either source.
    """
    for ref, summary, entry in network_entries:
        comparisons = [
            row
            for inventory in inventories
            for row in compare_with_inventory(summary, inventory)
        ]
        if not comparisons:
            continue
        entry["comparisons"] = comparisons
        contradicted = {
            asset
            for row in comparisons
            if row["relation"] == "contradiction"
            for asset in row["artifactRefs"]
        }
        if not contradicted:
            continue
        entry["limitations"] = sorted(
            {*entry["limitations"], "contradicted_by_service_inventory"}
        )
        for index, item in enumerate(observations):
            if item.provenance.get("networkConfigSummary") != ref:
                continue
            observations[index] = item.model_copy(
                update={
                    "coverage": [
                        (
                            row.model_copy(update={"status": "partial"})
                            if set(row.assets) & contradicted
                            and row.status == "complete"
                            else row
                        )
                        for row in item.coverage
                    ]
                }
            )


def _verify_dns_report(summary, native_body):
    """Only retained native observations determine DNS coverage and findings."""
    if not summary.evidence_ref.startswith("art_"):
        raise ValueError("DNS summary must reference retained native evidence")
    plan = build_dns_query_plan(summary.settings, summary.resolver)
    normalized = summarize_dns_assessment(
        plan, json.loads(native_body), summary.evidence_ref
    )
    if normalized != summary:
        raise ValueError("DNS summary differs from retained execution evidence")
    return normalized


def _dns_observation(request, summary, ref):
    """Resolver-view policy observations are not independent DNS validation."""
    assets = sorted(
        {
            "dns://" + q.name
            for q in (*summary.settings.questions, *summary.settings.allowed_followups)
        }
        | {"dns://" + check.subject for check in summary.settings.checks}
    )
    if set(assets) - set(request.scope.assets) or set(assets) & set(
        request.scope.exclusions
    ):
        raise ValueError("DNS names outside admitted assessment scope")
    findings = [
        Finding(
            source="dns",
            tool="https-resolver",
            rule_id=item.code,
            asset="dns://" + item.subject,
            native_id=content_key([item.check, item.subject, item.selector, item.code]),
            evidence_refs=[summary.evidence_ref],
        )
        for item in summary.checks
        if item.status in {"missing", "malformed", "revoked"}
        or item.code == "cname_loop_observed"
    ]
    # A finding can occur in overlapping explicit check selections. Preserve
    # one semantic identity while retaining all selected coverage in the plan.
    findings = list({finding.finding_id: finding for finding in findings}.values())
    return Observation(
        scope=request.scope,
        observed_at=summary.execution.checkpoint_at,
        expires_at=summary.coverage_expires_at or summary.execution.checkpoint_at,
        findings=findings,
        coverage=[
            Coverage(
                source="dns",
                tool="https-resolver",
                assets=assets,
                rule_ids=[],
                all_rules=True,
                config_ref=summary.comparison_key,
                status="complete" if summary.status == "complete" else "partial",
                evidence_method="deterministic_check",
            )
        ],
        provenance={
            "dnsSummary": ref,
            "dnsNativeReport": summary.evidence_ref,
            "dnsResolver": summary.resolver.endpoint,
            "dnsInterpretation": summary.interpretation,
            "dnsValidation": "Resolver assertions only; independent cryptographic validation unverified.",
        },
    )


def _tls_observation(
    request, summary: TLSAssessmentSummary, ref: str, created_at: datetime
) -> Observation:
    """Positive sampled TLS evidence, without claiming backend-wide absence."""
    if (
        summary.origin not in request.scope.assets
        or summary.origin in request.scope.exclusions
    ):
        raise ValueError("TLS origin outside admitted assessment scope")
    findings = []
    for item in summary.findings:
        if (
            item.get("evidenceRef") != summary.evidence_ref
            or summary.evidence_ref == "unavailable"
        ):
            raise ValueError(
                "TLS finding evidence differs from retained native records"
            )
        findings.append(
            Finding(
                source="tls",
                tool="openssl",
                rule_id=item["code"],
                asset=summary.origin,
                native_id=content_key(
                    [item["code"], item["protocol"], item.get("cipher")]
                ),
                evidence_refs=[summary.evidence_ref],
            )
        )
    if summary.execution.get("startedAt"):
        created_at = datetime.fromisoformat(summary.execution["startedAt"])
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=findings,
        coverage=[
            Coverage(
                source="tls",
                tool="openssl",
                assets=[summary.origin],
                rule_ids=sorted({f.rule_id for f in findings}),
                all_rules=False,
                config_ref=summary.comparison_key,
                status="partial",
                evidence_method="deterministic_check",
            )
        ],
        provenance={
            "tlsSummary": ref,
            "tlsNativeReport": summary.evidence_ref,
            "tlsInterpretation": summary.interpretation,
        },
    )


def _web_observation(
    request, summary: WebAssessmentSummary, ref: str, created_at: datetime
) -> Observation:
    """ZAP findings as web coverage of one origin, mode and identity."""
    result, admission = summary.result, summary.admission
    allowed_evidence = {summary.native_ref}
    if admission.mode == "known-issues":
        allowed_evidence.add(summary.messages_ref)
    if any(not set(f.evidence_refs) <= allowed_evidence for f in result.findings):
        raise ValueError("finding evidence differs from retained native records")
    if any(f.asset not in request.scope.assets for f in result.findings):
        raise ValueError("web finding outside admitted assessment scope")
    assets = [a for a in result.examined_assets if a in request.scope.assets]
    identity = admission.identity.name if admission.identity else "anonymous"
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=result.findings,
        coverage=[
            Coverage(
                source="web",
                tool="zap",
                assets=assets,
                rule_ids=[],
                all_rules=summary.status == "complete",
                # Mode, identity, admitted routes and the routes actually
                # tested decide what absence can mean: a finding on a route
                # this crawl never reached was not reassessed.
                config_ref=content_key(
                    [
                        "web",
                        admission.mode,
                        admission.active_strength,
                        identity,
                        [r.model_dump(mode="json") for r in admission.routes],
                        admission.exclusions,
                        sorted(summary.coverage.tested_routes),
                    ]
                    + (
                        [
                            [p.sha256 for p in summary.template_provenance],
                            [
                                (t.template_id, t.route)
                                for t in summary.coverage.templates
                            ],
                        ]
                        if admission.mode == "known-issues"
                        else []
                    )
                ),
                status=(
                    "complete"
                    if summary.status == "complete" and assets
                    else (
                        "authentication_failed"
                        if summary.coverage.authentication is not None
                        and summary.coverage.authentication.status == "failed"
                        else "partial"
                    )
                ),
                intelligence={"version": summary.execution.version or "unavailable"},
            )
        ],
        provenance={
            "webSummary": ref,
            "webNativeReport": summary.native_ref or "unavailable",
            "webPlan": summary.plan_ref or "unavailable",
            "webMode": admission.mode,
            "webIdentity": identity,
        },
    )


def _cloud_control_evidence(summary: CloudAssessmentSummary):
    """Positive observations prove only executed checks in the admitted population.

    Prowler's retained epoch is in Unix seconds (also retained unchanged). Aware
    ISO timestamps are supported when no epoch is supplied; unknown timestamps
    cannot acquire the artifact's publication time as a new observation date.
    """
    checks = summary.check_evidence or []
    reasons, observed = set(), []
    admission = summary.admission
    if not checks or not summary.native_ref:
        reasons.add("check_records_unavailable")
    if summary.status != "complete" or summary.coverage.checks_without_results:
        reasons.add("collection_incomplete")
    by_rule = {}
    for check in checks:
        if admission.checks and check.check_id not in admission.checks:
            reasons.add("unadmitted_check_result")
        by_rule.setdefault(check.check_id, set()).add(check.region)
        if (
            check.provider != admission.provider
            or check.account != admission.account
            or check.region not in admission.regions
            or not check.resource_uids
        ):
            reasons.add("record_scope_unknown_or_unadmitted")
        if check.muted or check.status == "MANUAL":
            reasons.add("suppressed_or_manual_result")
        try:
            if check.observed_timestamp is not None:
                stamp = datetime.fromtimestamp(check.observed_timestamp, UTC)
            elif isinstance(check.observed_time, str):
                stamp = datetime.fromisoformat(check.observed_time)
                if stamp.tzinfo is None:
                    raise ValueError("unknown timezone")
            else:
                raise ValueError("no observation time")
            observed.append(stamp.astimezone(UTC))
        except (ValueError, OverflowError, OSError):
            reasons.add("observation_time_unknown")
    if any(set(admission.regions) - regions for regions in by_rule.values()):
        reasons.add("region_population_incomplete")
    if len({stamp.date() for stamp in observed}) > 1:
        reasons.add("multiple_observation_dates")
    known_times = observed and len(observed) == len(checks)
    return (
        sorted(reasons),
        min(observed) if known_times else None,
        max(observed) if known_times else None,
    )


def _cloud_observation(
    request, summary: CloudAssessmentSummary, ref: str, created_at: datetime
) -> Observation:
    """Prowler findings as cloud coverage of one account's admitted selection.

    The summary's own invariants already refuse a clean outcome over partial
    coverage; this keeps its status rather than deriving a better one.
    """
    result, admission = summary.result, summary.admission
    if any(not set(f.evidence_refs) <= {summary.native_ref} for f in result.findings):
        raise ValueError("finding evidence differs from retained native records")
    if any(f.asset not in request.scope.assets for f in result.findings):
        raise ValueError("cloud finding outside admitted assessment scope")
    assets = [a for a in result.examined_assets if a in request.scope.assets]
    if summary.status == "complete" and assets:
        status = "complete"
    elif any(d.kind == "credentials_rejected" for d in summary.diagnostics):
        status = "authentication_failed"
    elif summary.outcome == "execution_failed":
        status = "failed"
    else:
        status = "partial"
    control_limits, earliest, latest = _cloud_control_evidence(summary)
    # Every contributing record must already exist, while the oldest record
    # still decides expiry. Neither future nor stale rows borrow another's age.
    observed_at = latest or created_at
    return Observation(
        scope=request.scope,
        observed_at=observed_at,
        expires_at=(earliest or created_at) + timedelta(days=1),
        findings=result.findings,
        coverage=[
            Coverage(
                source="cloud",
                tool="prowler",
                assets=assets,
                rule_ids=summary.coverage.checks_with_results,
                # Only named results can prove a check, never an omitted rule.
                all_rules=False,
                evidence_method=(
                    "unclassified" if control_limits else "deterministic_check"
                ),
                # Absence is comparable only for the same regions, checks or
                # services and Prowler version.
                config_ref=content_key(
                    [
                        "cloud",
                        admission.provider,
                        sorted(admission.regions),
                        sorted(admission.checks),
                        sorted(admission.services),
                        summary.execution.version,
                    ]
                ),
                status=status,
                intelligence={"version": summary.execution.version or "unavailable"},
            )
        ],
        provenance={
            "cloudSummary": ref,
            "cloudNativeReport": summary.native_ref or "unavailable",
            "cloudAccount": f"{admission.provider}:{admission.account}",
            "cloudOutcome": summary.outcome,
            "cloudControlEvidence": (
                ", ".join(control_limits) if control_limits else "executed_checks_only"
            ),
        },
    )


def _game_math_observation(
    request,
    summary: GameMathAssessment,
    ref: str,
    created_at: datetime,
    *,
    verified=False,
    case_basis=None,
) -> Observation:
    """Specification violations as game-math coverage of one game.

    Coverage is complete only when every check reached a decision, so
    insufficient precision or a stopped run stays partial. The summary's own
    invariants refuse a consistent outcome over partial evidence.
    """
    if summary.game_ref not in request.scope.assets:
        raise ValueError("game outside admitted assessment scope")
    rules = {row.rule for row in summary.violations if row.rule != "simulated-rtp"}
    if any(row.declared_rtp is not None for row in summary.theoretical):
        rules.add("declared-rtp")
    if any(row.declared_immediate_bust is not None for row in summary.theoretical):
        rules.add("declared-immediate-bust")
    simulation = summary.simulation
    if summary.settlement_cases or (simulation and simulation.source == "records"):
        rules |= {"settlement", "outcome-support"}
    verified_basis = ["retained-input-replay"] if verified else []
    coverage = [
        Coverage(
            evidence_method="deterministic_check" if verified else "unclassified",
            source="game-math",
            tool="game-math",
            assets=[summary.game_ref],
            rule_ids=sorted(rules),
            config_ref=content_key(["game-math", summary.spec_digest, *verified_basis]),
            status="complete" if summary.covered else "partial",
        )
    ]
    if verified and rules & {"settlement", "outcome-support"}:
        coverage[0].rule_ids = sorted(rules - {"settlement", "outcome-support"})
        coverage.append(
            Coverage(
                source="game-math",
                tool="game-math",
                assets=[summary.game_ref],
                rule_ids=["settlement", "outcome-support"],
                evidence_method="deterministic_check",
                config_ref=content_key(["game-math", summary.spec_digest, case_basis]),
                status="complete" if summary.covered else "partial",
            )
        )
    if simulation is not None:
        coverage.append(
            Coverage(
                evidence_method="deterministic_check" if verified else "unclassified",
                source="game-math",
                tool="game-math",
                assets=[summary.game_ref],
                rule_ids=["simulated-rtp"],
                # A model run cannot establish absence of an implementation's
                # distribution defect, even under the same specification.
                config_ref=content_key(
                    [
                        "game-math",
                        summary.spec_digest,
                        simulation.source,
                        *verified_basis,
                    ]
                ),
                status="complete" if summary.covered else "partial",
            )
        )
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=[
            Finding(
                source="game-math",
                tool="game-math",
                rule_id=row.rule,
                asset=summary.game_ref,
                native_id=row.identity,
                evidence_refs=[ref, *summary.job.input_refs.values()]
                if verified
                else [ref],
            )
            for row in summary.violations
        ],
        coverage=coverage,
        provenance={
            "gameMathSummary": ref,
            "gameMathSpec": summary.spec_digest,
            "gameMathSource": summary.provenance.source_ref,
            "gameMathApproval": summary.provenance.approval_ref or "unavailable",
            "gameMathOutcome": summary.outcome,
            "gameMathInputVerification": "reproduced" if verified else "unverified",
        },
    )


def _verify_application_access_report(summary, spec_body, capture_body):
    from moonmind.security.application_access_target import (
        ApplicationAccessCapture,
        validate_capture_spec,
    )

    if summary.job is None:
        raise ValueError("application access report requires retained job inputs")
    spec = ApplicationAccessSpec.model_validate_json(spec_body)
    capture = ApplicationAccessCapture.model_validate_json(capture_body)
    validate_capture_spec(spec, capture)
    verify_report_evidence(summary, spec, capture.bundle, spec_body, capture_body)
    return spec, capture


def _application_access_observation(request, summary, spec, capture, ref, created_at):
    origin = capture.scope.web.origin
    if origin not in request.scope.assets:
        raise ValueError("application access target outside admitted assessment scope")
    evidence = [ref, summary.job.input_refs["spec"], summary.job.input_refs["capture"]]
    # The reviewed case and complete target scope are part of comparability.
    # Removing an identity, object, predicate or route cannot establish a fix.
    config = content_key(
        ["application-access", summary.spec_digest, capture.scope_digest]
    )
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=[
            Finding(
                source="application-access",
                tool="application-access",
                rule_id=row.case_ref,
                asset=origin,
                native_id=content_key(
                    [row.case_ref, row.identity_ref, row.resource_ref]
                ),
                evidence_refs=evidence,
            )
            for row in summary.cases
            if row.outcome == "finding"
        ],
        coverage=[
            Coverage(
                source="application-access",
                tool="application-access",
                assets=[origin],
                rule_ids=[row.case_ref for row in summary.cases],
                config_ref=config,
                status=summary.status,
                evidence_method="deterministic_check",
            )
        ],
        provenance={
            "applicationAccessSummary": ref,
            "applicationAccessSpec": summary.spec_digest,
            "applicationAccessScope": capture.scope_digest,
            "applicationAccessPolicy": spec.policy_ref,
            "applicationAccessPolicyReview": spec.policy_review_ref,
        },
    )


def _rgs_observation(request, summary: RgsAssessment, ref: str, created_at: datetime):
    if summary.game_ref not in request.scope.assets:
        raise ValueError("game outside admitted assessment scope")
    violations = [row for row in summary.checks if row.decision == "violation"]
    omitted = max(0, len(violations) - 4096)
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=[
            Finding(
                source="rgs-scenarios",
                tool="rgs-scenarios",
                rule_id=row.rule,
                asset=summary.game_ref,
                native_id=f"{row.scenario}:{row.rule}:{row.operation}",
                evidence_refs=[ref],
            )
            for row in violations[:4096]
        ],
        coverage=[
            Coverage(
                source="rgs-scenarios",
                tool="rgs-scenarios",
                assets=[summary.game_ref],
                rule_ids=sorted({row.rule for row in summary.checks}),
                config_ref=content_key(
                    ["rgs-scenarios", summary.spec_digest, summary.traces_source_ref]
                ),
                status=(
                    "complete"
                    if summary.status == "complete" and not omitted
                    else "partial"
                ),
            )
        ],
        provenance={
            "rgsSummary": ref,
            "rgsSpec": summary.spec_digest,
            "rgsTraces": summary.traces_digest,
            **({"rgsFindingsOmitted": str(omitted)} if omitted else {}),
        },
    )


def _rng_observation(request, summary: RngAssessment, ref: str, created_at: datetime):
    """Frequency coverage names only the performed raw or final-outcome tests."""
    if summary.game_ref not in request.scope.assets:
        raise ValueError("game outside admitted assessment scope")
    coverage, findings = [], []
    for section, run in (("raw", summary.raw), ("mapped", summary.mapped)):
        if run is None:
            continue
        for row in run.results:
            rule = f"rng-{section}-{row.test}"
            decided = row.decision in {"anomaly", "no_anomaly_detected"}
            coverage.append(
                Coverage(
                    source="rng",
                    tool="rng",
                    evidence_method="deterministic_check",
                    assets=[summary.game_ref],
                    rule_ids=[rule],
                    config_ref=content_key(
                        ["rng", summary.spec_digest, section, row.test]
                    ),
                    status=(
                        "complete"
                        if decided and summary.status == "complete"
                        else "partial"
                    ),
                )
            )
            if row.decision == "anomaly":
                findings.append(
                    Finding(
                        source="rng",
                        tool="rng",
                        rule_id=rule,
                        asset=summary.game_ref,
                        native_id=rule,
                        evidence_refs=[ref],
                    )
                )
    # A review-only report accounts for missing reviewer evidence explicitly;
    # diagnostic success never establishes implementation or crypto assurance.
    if not coverage:
        coverage.append(
            Coverage(
                source="rng",
                tool="rng",
                assets=[summary.game_ref],
                rule_ids=["implementation-review"],
                evidence_method="agent_interpretation",
                config_ref=summary.spec_digest,
                status=(
                    "complete"
                    if summary.status == "complete"
                    and all(
                        r.status != "unverified" for r in summary.implementation_review
                    )
                    else "partial"
                ),
            )
        )
    return Observation(
        scope=request.scope,
        observed_at=created_at,
        expires_at=created_at + timedelta(days=1),
        findings=findings,
        coverage=coverage,
        provenance={
            "rngSummary": ref,
            "rngSpec": summary.spec_digest,
            "rngOutcome": summary.outcome,
            "rngCryptographicSecurity": "unverified",
        },
    )


def _previous_pack(previous, pack):
    """This pack's metadata in a previous report: exact edition, else its only one."""
    if not previous:
        return None
    exact = [p for p in previous if (p["id"], p["edition"]) == (pack.id, pack.edition)]
    same = [p for p in previous if p["id"] == pack.id]
    return (exact or (same if len(same) == 1 else [None]))[0]


def _names_requirements(record, ids) -> bool:
    """Whether a collected record names any of these requirements.

    A record whose requirement IDs cannot be read stays with every pack, so a
    malformed record remains visible as invalid evidence.
    """
    named = record.get("requirementIds") if isinstance(record, dict) else None
    if not isinstance(named, list):
        return True
    return any(isinstance(key, str) and key in ids for key in named)


def profile_inputs(pack, profile):
    """A pack's validated profile, or None when the profile is invalid."""
    from moonmind.security.pack_readiness import profile_model

    try:
        return profile_model(pack).model_validate(profile or {})
    except ValidationError:
        return None


def _pack_failure(label, exc, field, model=None):
    """One admission failure per selected pack, without echoing input values."""
    from moonmind.security.evidence_exports import validation_summary
    from moonmind.security.framework_packs import VersionedFrameworkPack

    if isinstance(exc, ToolFailure):
        return ToolFailure(
            exc.error_code, f"{label}.{field}: {exc.message}", exc.retryable
        )
    if isinstance(exc, TemporalArtifactError):
        code = getattr(exc, "code", None) or (
            "POLICY_VIOLATION"
            if isinstance(exc, TemporalArtifactAuthorizationError)
            else "INVALID_INPUT"
        )
        return ToolFailure(
            code, f"{label}.{field} is unreadable ({type(exc).__name__})", exc.retryable
        )
    if isinstance(exc, ValidationError):
        detail = validation_summary(exc, model or VersionedFrameworkPack)
    elif isinstance(exc, (UnicodeError, json.JSONDecodeError, RecursionError)):
        detail = "artifactRef must contain valid framework pack JSON"
    elif isinstance(exc, ValueError):
        # The compiler and loader use fixed diagnostics; Pydantic input and
        # JSON decoder errors (which can contain source text) are handled above.
        detail = str(exc)
    else:
        raise exc
    return ToolFailure("INVALID_INPUT", f"Invalid {label}: {detail}", False)


def _pack_output(pack: dict, keys) -> dict:
    """Compact activity output; pack narrative stays in the retained report."""
    output = {key: pack[key] for key in keys}
    if readiness := pack.get("readiness"):
        output["readiness"] = readiness["readiness"]
        output["unresolvedRequirementCount"] = len(readiness["unresolvedRequirements"])
    return output


class AssessmentExecution:
    #: Recorded as each written artifact's producer.
    producer = TOOL_NAME

    def __init__(
        self,
        service: Any,
        *,
        principal: str,
        context: Mapping[str, Any],
        access: ArtifactAccessContext,
    ):
        self.service = service
        self.principal = principal
        self.access = ArtifactAccessContext.require(access)
        self.context = context
        self.execution = {
            "namespace": context["namespace"],
            "workflow_id": context["workflow_id"],
            "run_id": context["run_id"],
        }
        # Digests of the exact bytes this execution read or wrote.
        self.digests: dict[str, str] = {}
        # Current documentary revisions read once per assessment: None when
        # readable, otherwise the reason they were not.
        self.organisational_availability: dict[str, str | None] = {}
        # Seals also verify history an admitted baseline's own seal verified.
        self.seal_access = self.access

    async def read(self, ref: str) -> tuple[Any, bytes]:
        _check_cancelled()
        # Always authorize current inputs before consulting a saved result.
        artifact, body = await self.service.read(artifact_id=ref, access=self.access)
        if len(body) > _MAX_INPUT_BYTES:
            raise ToolFailure(
                "INVALID_INPUT", "Security artifact exceeds the input bound.", False
            )
        self.digests[ref] = hashlib.sha256(body).hexdigest()
        return artifact, body

    async def digest(self, ref: str) -> str:
        if ref not in self.digests:
            await self.read(ref)
        return self.digests[ref]

    async def seal(self, root: str, dependencies) -> None:
        """Certify the exact evidence a root cites before it is reused or published.

        An existing seal is immutable, so a retry keeps it. Missing, denied,
        corrupt or mismatched required evidence fails the seal.
        """
        if await _proof(self.service, root, self.access) is None:
            await _record(self.service, root, await dependencies(), self.seal_access)

    async def _scan_dependencies(self, refs, work, history):
        return [
            *(
                ArtifactDependency(ref, self.digests[ref], True, "security.input")
                for ref in refs
            ),
            *[
                ArtifactDependency(ref, await self.digest(ref), True, "security.native")
                for ref in _native_refs(work)
            ],
            *_history_evidence(_scan_citations(work), history),
        ]

    async def game_math_inputs(self, ref, summary):
        """Recheck current job/input authority without repeating completed math."""
        from moonmind.security.game_math_evidence import MAX_INPUT_BYTES

        refs = {"assessment": ref}
        refs["jobManifest"] = await self.service.verify_game_math_job_output(
            artifact_id=ref, job=summary.job, access=self.access
        )
        bodies = {}
        for name, input_ref in summary.job.input_refs.items():
            _, bodies[name] = await self.read(input_ref)
            refs[name] = input_ref
        if (
            sum(map(len, bodies.values())) > MAX_INPUT_BYTES
            or {name: hashlib.sha256(body).hexdigest() for name, body in bodies.items()}
            != summary.job.input_digests
        ):
            raise ValueError("game math retained inputs differ or exceed their bound")
        return refs, bodies

    async def revalidate_game_math_inputs(self, inputs):
        for ref, (_, raw) in inputs.items():
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            if (
                isinstance(payload, dict)
                and payload.get("schemaVersion") == "game-math-assessment/v1"
                and payload.get("job") is not None
            ):
                await self.game_math_inputs(
                    ref, GameMathAssessment.model_validate(payload)
                )
    async def product_evidence(self, components, records=()) -> list[str]:
        """Check retained evidence through the existing artifact authority.

        A URL or a producer's availability label does not prove record access.
        Missing private records remain reportable, without admitting their bytes
        or making them required dependencies of otherwise completed work.
        """
        rows = [*components, *records]
        refs = list(
            dict.fromkeys(
                ref for row in rows for ref in _artifact_refs(row.evidence_refs)
            )
        )
        if len(refs) > 128:
            raise ValueError("product evidence exceeds the reference bound")
        available, unavailable = [], {}
        total = 0
        for ref in refs:
            try:
                _, body = await self.read(ref)
                total += len(body)
                if total > _MAX_INPUT_BYTES * 2:
                    raise ValueError("product evidence exceeds the byte bound")
                available.append(ref)
            except (
                TemporalArtifactNotFoundError,
                TemporalArtifactAuthorizationError,
                TemporalArtifactStateError,
                TemporalArtifactValidationError,
                TemporalArtifactStorageAccessError,
                TemporalArtifactUnavailableError,
            ) as exc:
                unavailable[ref] = type(exc).__name__
        for row in rows:
            artifact_refs = _artifact_refs(row.evidence_refs)
            missing = [
                f"{ref} ({unavailable[ref]})"
                for ref in artifact_refs
                if ref in unavailable
            ]
            reason = (
                "No readable retained artifact evidence; external references are Unverified."
                if not artifact_refs
                else "Evidence unavailable: " + ", ".join(missing) if missing else None
            )
            if reason:
                if hasattr(row, "stage"):
                    row.status = "unverified"
                    row.reason = f"{row.reason}; {reason}"[:1024]
                else:
                    row.omission_reason = "; ".join(
                        filter(None, [row.omission_reason, reason])
                    )[:1024]
        return available

    async def write(
        self, payload: bytes, *, kind: str, key: str, content_type="application/json"
    ) -> str:
        _check_cancelled()
        artifact, _ = await self.service.put_content_addressed_payload_complete(
            principal=self.principal,
            payload=payload,
            content_type=content_type,
            scope="security-assessments",
            redaction_level="restricted",
            operator_output=True,
            link={**self.execution, "link_type": kind},
            metadata_json={
                "artifact_type": "security_assessment",
                "producer": self.producer,
                "subject": key,
                "sensitivity": "restricted",
                "step_id": self.context["node_id"],
            },
        )
        self.digests[artifact.artifact_id] = hashlib.sha256(payload).hexdigest()
        return artifact.artifact_id

    async def saved(
        self, *, kind: str, key: str, latest: bool = False
    ) -> tuple[str, dict] | None:
        artifacts = await self.service.list_for_execution(
            **self.execution, link_type=kind, access=self.access
        )
        # Immutable results reuse their original bytes; a checkpoint journal
        # resumes its newest recorded budget and cursor state.
        for artifact in artifacts if latest else reversed(artifacts):
            if (artifact.metadata_json or {}).get("subject") != key:
                continue
            if getattr(artifact.status, "value", artifact.status) != "complete":
                continue
            _, body = await self.read(artifact.artifact_id)
            return artifact.artifact_id, json.loads(body)
        return None

    async def _import_github_alerts(
        self, request: AssessmentRequest, observations: list, scan_key: str
    ) -> dict:
        from moonmind.workflows.adapters.github_service import GitHubService

        native, usage = await GitHubService().read_security_alerts(
            request.github_alerts, admitted_workflow_id=self.execution["workflow_id"]
        )
        # Sanitized native evidence is durable before any projection.
        native_ref = await self.write(
            _json(native), kind="security.github-alerts", key=scan_key
        )
        observed_at = datetime.fromisoformat(usage["completedAt"])
        imported, projection = alert_observation(
            request, native, native_ref, observed_at
        )
        projection["interval"] = {
            "startedAt": usage["startedAt"],
            "completedAt": usage["completedAt"],
        }
        projection["usage"] = {
            key: usage[key] for key in ("requests", "items", "bytes")
        }
        projection["correlation"] = correlate_alerts(native, imported, observations)
        observations.append(imported)
        return {
            "projection": projection,
            "outcome": "complete" if imported.complete(observed_at) else "incomplete",
        }

    async def retained_pack(self, selection):
        """The selected pack's bytes, as a retained artifact the report cites."""
        from moonmind.security.framework_packs import load_declared_pack
        from moonmind.security.framework_registry import installed_pack

        if selection.artifact_ref is None:
            raw, pack = installed_pack(selection.pack_id)
            if (pack.edition, pack.revision) != (selection.edition, selection.revision):
                raise ValueError(
                    "installed framework pack edition/revision differs from the selection;"
                    f" the installed edition is {pack.edition} revision {pack.revision}"
                )
            digest = hashlib.sha256(raw).hexdigest()
            # Retries and reruns in this execution cite the same retained bytes.
            saved = await self.saved(kind="security.framework-pack", key=digest)
            if saved and self.digests[saved[0]] == digest:
                return saved[0], digest, pack
            ref = await self.write(raw, kind="security.framework-pack", key=digest)
            return ref, digest, pack
        _, raw = await self.read(selection.artifact_ref)
        if self.digests[selection.artifact_ref] != selection.sha256:
            raise ValueError("sha256 differs from the pack artifact")
        pack = load_declared_pack(
            raw,
            pack_id=selection.pack_id,
            edition=selection.edition,
            revision=selection.revision,
        )
        return selection.artifact_ref, selection.sha256, pack

    async def pack_readiness(
        self, pack, selection, scope, evidence, shared_ids, *, context
    ):
        """Evaluate a profile pack's recorded evidence, read once per assessment.

        Review evidence collected by this assessment (identity lifecycle or
        change control) is judged by each pack for its own requirement IDs.
        """
        from moonmind.security.framework_registry import pack_behavior
        from moonmind.security.pack_readiness import (
            evaluate_readiness,
            input_refs,
            parse_evidence,
        )

        behavior = pack_behavior(pack)
        collected = list(context["collected"])
        ids = {row.id for row in pack.requirements}
        records, invalid = [], []
        for ref in dict.fromkeys([*selection.evidence_refs, *collected]):
            if ref not in evidence:
                _, body = await self.read(ref)
                try:
                    evidence[ref] = json.loads(body)
                except (UnicodeError, json.JSONDecodeError, RecursionError):
                    evidence[ref] = None
            if ref not in selection.evidence_refs and not _names_requirements(
                evidence[ref], ids
            ):
                # Collected for another selected pack, not invalid evidence here.
                continue
            try:
                records.append(parse_evidence(behavior, evidence[ref], ref))
            except ValueError:
                invalid.append(ref)
        # Collected records name every framework they can support.
        shared = set(shared_ids) | {
            key
            for record in records
            if record.artifact_ref in collected
            for key in record.requirement_ids
        }
        audit = None
        if selection.audit_ref:
            if behavior.records_model is None:
                raise ValueError(
                    "This framework accepts evidenceRefs only for audit evidence"
                )
            _, body = await self.read(selection.audit_ref)
            audit = behavior.records_model.model_validate_json(body)
        readiness = evaluate_readiness(
            pack,
            behavior,
            profile=selection.profile,
            period=selection.period,
            choices=selection.requirement_choices,
            records=records,
            audit=audit,
            invalid_refs=invalid,
            admitted_assets=scope.assets,
            shared_requirement_ids=frozenset(shared),
            availability=self.organisational_availability,
            now=context["now"],
            previous=context["previous"],
            previous_ref=context["previousRef"],
        )
        refs = [
            *selection.evidence_refs,
            *collected,
            *([selection.audit_ref] if selection.audit_ref else []),
            *input_refs(
                pack, behavior, profile=selection.profile, records=records, audit=audit
            ),
            # Documentary revisions the behavior reviewed outside the plan.
            *(
                ref
                for ref in behavior.organisational_refs(
                    profile_inputs(pack, selection.profile)
                )
                if self.organisational_availability.get(ref, "unread") is None
            ),
        ]
        for ref in dict.fromkeys(refs):
            await self.digest(ref)
        return readiness, list(dict.fromkeys(refs))

    async def read_organisational_evidence(self, selections, packs):
        """Read each current documentary revision once for every selected pack.

        An unreadable revision is recorded with its reason; the requirement that
        cites it stays a gap. The control evaluator reuses these results.
        """
        from moonmind.security.framework_registry import pack_behavior

        refs = []
        for selection, pack in zip(selections, packs):
            for choice in selection.requirement_choices.values():
                for request in choice.organisational_evidence:
                    refs.extend(r.artifact_ref for r in request.revisions[-1:])
            if pack.profile is not None:
                inputs = profile_inputs(pack, selection.profile)
                if inputs is not None:
                    refs.extend(pack_behavior(pack).organisational_refs(inputs))
        total = 0
        for ref in dict.fromkeys(refs):
            if ref in self.organisational_availability:
                continue
            try:
                if total > _MAX_INPUT_BYTES * 2:
                    raise ValueError("organisational evidence exceeds byte bound")
                _, body = await self.read(ref)
                total += len(body)
                if total > _MAX_INPUT_BYTES * 2:
                    raise ValueError("organisational evidence exceeds byte bound")
                self.organisational_availability[ref] = None
            except (
                TemporalArtifactNotFoundError,
                TemporalArtifactAuthorizationError,
                TemporalArtifactStateError,
                TemporalArtifactValidationError,
                TemporalArtifactStorageAccessError,
                TemporalArtifactUnavailableError,
                ToolFailure,
                ValueError,
            ) as exc:
                self.organisational_availability[ref] = type(exc).__name__

    async def load_selected_pack(self, selection, index):
        """Read and verify one selected pack before any evidence is evaluated."""
        from moonmind.security.framework_packs import verify_source_documents

        label = f"frameworkPacks[{index}] ({selection.pack_id})"
        try:
            artifact_ref, digest, pack = await self.retained_pack(selection)
            try:
                # Operator-owned sources pass the same artifact owner and digest
                # check as the pack before any native collection starts.
                await verify_source_documents(pack, self.digest)
            except TemporalArtifactError as exc:
                raise ToolFailure(
                    getattr(exc, "code", None)
                    or (
                        "POLICY_VIOLATION"
                        if isinstance(exc, TemporalArtifactAuthorizationError)
                        else "INVALID_INPUT"
                    ),
                    f"source document is unreadable ({type(exc).__name__})",
                    exc.retryable,
                ) from None
        except Exception as exc:
            raise _pack_failure(label, exc, "artifactRef") from None
        return artifact_ref, digest, pack

    async def read_declared_pack(
        self,
        selection,
        index,
        scope,
        now,
        evidence=None,
        loaded=None,
        shared_ids=(),
        context=None,
    ):
        from moonmind.security.framework_packs import (
            compile_framework_plan,
            readiness_metadata,
            retained_pack_metadata,
        )

        label = f"frameworkPacks[{index}] ({selection.pack_id})"
        evidence = {} if evidence is None else evidence
        artifact_ref, digest, pack = loaded or await self.load_selected_pack(
            selection, index
        )
        model = None
        try:
            readiness, refs = None, []
            if pack.profile is not None:
                from moonmind.security.pack_readiness import profile_model

                model = profile_model(pack)
                readiness, refs = await self.pack_readiness(
                    pack,
                    selection,
                    scope,
                    evidence,
                    frozenset(shared_ids),
                    context=context
                    or {
                        "collected": (),
                        "now": now,
                        "previous": None,
                        "previousRef": None,
                    },
                )
            elif selection.profile or selection.evidence_refs or selection.audit_ref:
                raise ValueError(
                    "profile, evidenceRefs and auditRef need a pack that declares profile inputs"
                )
            plan, diagnostics = compile_framework_plan(
                pack,
                scope=scope,
                period=selection.period,
                choices=selection.requirement_choices,
                now=now,
                readiness=readiness,
            )
            metadata = retained_pack_metadata(
                pack, artifact_ref=artifact_ref, sha256=digest, now=now
            )
            if readiness is not None:
                metadata["readiness"] = readiness_metadata(pack, readiness)
                metadata["inputRefs"] = refs
        except Exception as exc:
            raise _pack_failure(label, exc, "evidence", model) from None
        metadata["diagnostics"] = diagnostics
        return plan.requirements, metadata

    async def previous_framework_metadata(self, ref):
        from moonmind.security.legacy_framework_reports import (
            legacy_pack_metadata,
            legacy_readiness_report,
        )

        try:
            _, raw = await self.read(ref)
            document = json.loads(raw)
            if legacy_readiness_report(document):
                # Temporary reader: retained pre-unification readiness reports.
                packs = legacy_pack_metadata(document)
                if await _proof(self.service, ref, self.access) is not None:
                    return packs
                return None
            retained = ControlAssessment.model_validate(document)
            packs = retained.pack_metadata
            if (
                packs
                and all(
                    isinstance(p.get(field), str) and re.fullmatch(pattern, p[field])
                    for p in packs
                    for field, pattern in (
                        ("id", PACK_IDENTIFIER_PATTERN),
                        ("edition", PACK_EDITION_PATTERN),
                    )
                )
                and await _proof(self.service, ref, self.access) is not None
            ):
                return packs
        except (
            TemporalArtifactNotFoundError,
            TemporalArtifactAuthorizationError,
            TemporalArtifactStateError,
            TemporalArtifactValidationError,
            TemporalArtifactStorageAccessError,
            TemporalArtifactUnavailableError,
            ToolFailure,
            ValueError,
            RecursionError,
        ):
            # An unreadable history record makes only the comparison unavailable.
            # The current assessment still evaluates its own evidence.
            pass
        return None

    async def prepare_framework_pack(self, request, collected_evidence_refs=()):
        """Compile all selected packs and check aggregate bounds before collection.

        Called again with this assessment's collected review evidence, so every
        profile pack judges that evidence for its own requirements.
        """
        from moonmind.security.framework_packs import compare_selected_frameworks

        selections = request.selected_packs
        if not selections:
            return request, []
        requirements, packs = [], []
        now = datetime.now(UTC)
        loaded = [
            await self.load_selected_pack(selection, index)
            for index, selection in enumerate(selections)
        ]
        ids = [{row.id for row in pack.requirements} for _, _, pack in loaded]
        history = {}
        for selection in selections:
            ref = selection.previous_assessment_ref or request.previous_assessment_ref
            if ref and ref not in history:
                history[ref] = await self.previous_framework_metadata(ref)
        await self.read_organisational_evidence(
            selections, [pack for _, _, pack in loaded]
        )
        # Evidence records are read once and judged separately by each pack.
        # A record may name several packs' requirements; none transfers.
        evidence = {}
        for index, selection in enumerate(selections):
            ref = selection.previous_assessment_ref or request.previous_assessment_ref
            rows, metadata = await self.read_declared_pack(
                selection,
                index,
                request.scope,
                now,
                evidence,
                loaded[index],
                set().union(*(ids[:index] + ids[index + 1 :])),
                context={
                    "collected": tuple(collected_evidence_refs),
                    "now": now,
                    "previous": _previous_pack(history.get(ref), loaded[index][2]),
                    "previousRef": ref,
                },
            )
            requirements.extend(rows)
            packs.append(metadata)
        try:
            plan = ControlAssessmentPlan(requirements=requirements)
        except ValidationError as exc:
            # Every row has already passed its own pack's validation.
            error = exc.errors(include_input=False, include_url=False)[0]
            raise ToolFailure(
                "INVALID_INPUT", f"frameworkPacks.requirements: {error['msg']}", False
            ) from None

        for selection, metadata in zip(selections, packs):
            metadata["intelligenceChanges"] = []
            metadata["previousAssessmentStatus"] = "initial"
            ref = selection.previous_assessment_ref or request.previous_assessment_ref
            if ref:
                metadata["previousAssessmentRef"] = ref
        compare_selected_frameworks(packs, history)
        return request.model_copy(update={"control_assessment": plan}), packs

    async def prepare_controls(
        self,
        request,
        comparison,
        *,
        scan_ref,
        comparison_ref,
        now,
        review,
        review_status,
        review_readable,
        framework_pack_context=None,
    ):
        if request.control_assessment is None:
            return None
        from moonmind.security.control_assessments import assess_controls

        availability, readable, total = {}, [], 0
        refs = request.control_assessment.evidence_refs(current_only=True)
        for ref in refs:
            if ref in self.organisational_availability:
                # Read once with the framework packs that cite it.
                availability[ref] = self.organisational_availability[ref]
                if availability[ref] is None:
                    readable.append(ref)
                continue
            try:
                if total > _MAX_INPUT_BYTES * 2:
                    raise ValueError("control supporting evidence exceeds byte bound")
                _, body = await self.read(ref)
                total += len(body)
                if total > _MAX_INPUT_BYTES * 2:
                    raise ValueError("control supporting evidence exceeds byte bound")
                readable.append(ref)
                availability[ref] = None
            except (
                TemporalArtifactNotFoundError,
                TemporalArtifactAuthorizationError,
                TemporalArtifactStateError,
                TemporalArtifactValidationError,
                TemporalArtifactStorageAccessError,
                TemporalArtifactUnavailableError,
                ToolFailure,
                ValueError,
            ) as exc:
                availability[ref] = type(exc).__name__
        report = assess_controls(
            request.control_assessment,
            Comparison.model_validate(comparison),
            scan_ref=scan_ref,
            comparison_ref=comparison_ref,
            now=now,
            coverage_windows=comparison["observation"].get("coverageWindows", []),
            evidence_availability=availability,
            review_ref=request.review_ref,
            review_status=review_status,
        )
        if framework_pack_context:
            from moonmind.security.reporting_lens import reporting_lenses

            findings = Comparison.model_validate(comparison).observation.findings
            conclusions, coverage = Counter(), Counter()
            for result in report.requirements:
                key = (
                    result.requirement.framework_id,
                    result.requirement.framework_edition,
                )
                conclusions[key, result.conclusion] += 1
                coverage[key, result.coverage] += 1
            for pack in framework_pack_context:
                key = (pack["id"], pack["edition"])
                pack["conclusionCounts"] = {
                    value: conclusions[key, value]
                    for value in (
                        "satisfied",
                        "not_satisfied",
                        "inconclusive",
                        "not_assessed",
                    )
                }
                pack["coverageCounts"] = {
                    value: coverage[key, value]
                    for value in ("complete", "partial", "blocked", "not_assessed")
                }
                # Reporting lenses group this assessment's results and current
                # findings by category; they add no coverage.
                if lenses := reporting_lenses(pack, report.requirements, findings):
                    pack["reportingLenses"] = lenses
            if len(framework_pack_context) == 1:
                pack = framework_pack_context[0]
                report.framework_pack = pack
                report.intelligence_changes = pack["intelligenceChanges"]
                report.diagnostics = pack["diagnostics"]
            else:
                report.framework_packs = framework_pack_context
        document = report.model_dump(mode="json", by_alias=True)
        payload = _json(document)
        if len(payload) > MAX_RETAINED_REPORT_BYTES:
            raise ToolFailure(
                "INVALID_INPUT",
                "controlAssessment exceeds the 8 MiB retained report bound",
                False,
            )
        # Reevaluate accessibility, freshness and triage on every invocation;
        # identical effective evidence reuses its immutable original assessment.
        key = content_key(
            [
                {k: v for k, v in document.items() if k != "evaluatedAt"},
                {ref: self.digests[ref] for ref in readable},
            ]
        )
        saved = await self.saved(kind="security.control-assessment", key=key)
        if saved:
            root, document = saved
            report = ControlAssessment.model_validate(document)
        else:
            root = await self.write(
                payload, kind="security.control-assessment", key=key
            )

        async def dependencies():
            required = [scan_ref, comparison_ref, *readable]
            for pack in framework_pack_context or []:
                required.append(pack["artifactRef"])
                required.extend(
                    item["artifactRef"] for item in pack.get("sourceDocuments", [])
                )
                # Readiness evidence, its provenance and audit records.
                required.extend(pack.get("inputRefs", []))
            if review_readable:
                required.append(request.review_ref)
            if review is not None:
                required += review.evidence_refs()
            entries = [
                ArtifactDependency(
                    ref, await self.digest(ref), True, "security.control-evidence"
                )
                for ref in dict.fromkeys(required)
            ]
            # An initial result against a readable prior report also depends
            # on that report: it establishes the absence of a matching pack.
            prior_refs = dict.fromkeys(
                p["previousAssessmentRef"]
                for p in framework_pack_context or []
                if "previousAssessmentRef" in p
                and p["previousAssessmentStatus"] != "unavailable"
            )
            for ref in prior_refs:
                entries.append(
                    ArtifactDependency(ref, await self.digest(ref), True, BASELINE_ROLE)
                )
            return entries

        await self.seal(root, dependencies)
        return root, report

    async def project_snapshot_ref(self, project) -> str:
        """The saved project snapshot, retained once per execution by digest."""
        saved = await self.saved(kind="security.assessment-project", key=project.digest)
        if saved:
            return saved[0]
        return await self.write(
            _json(project.model_dump(mode="json", by_alias=True)),
            kind="security.assessment-project",
            key=project.digest,
        )

    async def load_security_plan(self, request, raw, readiness_ref=None):
        """Validate a ``security-plan/v1`` against its packs and saved snapshot.

        Reads only the selected pack artifacts and readiness results. No target
        authority, credential or network reference is resolved.
        """
        from moonmind.security.security_plan import (
            SecurityPlanError,
            parse_security_plan,
            validate_security_plan,
        )

        plan = parse_security_plan(raw) if isinstance(raw, bytes) else raw
        if request.assessment_project is None:
            raise SecurityPlanError(
                [
                    "subject.project: launch from the saved assessment project it was drafted from"
                ]
            )
        if not request.scope.equivalent(plan.scope):
            raise SecurityPlanError(["subject.scope: differs from the admitted scope"])
        packs, pack_refs = {}, []
        for index, standard in enumerate(plan.standards):
            try:
                ref, digest, pack = await self.retained_pack(standard)
            except Exception:
                raise SecurityPlanError(
                    [f"standards[{index}]: selected pack is unavailable"]
                ) from None
            if digest != standard.sha256:
                raise SecurityPlanError(
                    [f"standards[{index}].sha256: differs from the selected pack"]
                )
            packs[(standard.pack_id, standard.edition)] = pack
            pack_refs.append(ref)
        readiness = None
        if readiness_ref is not None:
            _, body = await self.read(readiness_ref)
            readiness = json.loads(body)
            if not isinstance(readiness, dict) or not all(
                isinstance(v, dict) for v in readiness.values()
            ):
                raise SecurityPlanError(
                    ["readinessRef: must map planned job IDs to readiness results"]
                )
        plan = validate_security_plan(
            plan,
            packs=packs,
            snapshot=request.assessment_project,
            now=datetime.now(UTC),
            readiness=readiness,
        )
        return plan, packs, pack_refs

    async def prepare_security_plan(self, request):
        """Validate, retain and seal a plan; an unchanged retry reuses it."""
        selection = request.security_plan
        if selection is None:
            return None
        from moonmind.security.security_plan import SecurityPlanError, plan_identity

        try:
            _, raw = await self.read(selection.plan_ref)
            plan, _, pack_refs = await self.load_security_plan(
                request, raw, selection.readiness_ref
            )
        except SecurityPlanError as exc:
            raise ToolFailure("INVALID_INPUT", f"securityPlan: {exc}", False) from None
        identity = plan_identity(plan)
        saved = await self.saved(kind="security.plan", key=identity)
        root = (
            saved[0]
            if saved
            else await self.write(
                _json(plan.model_dump(mode="json", by_alias=True)),
                kind="security.plan",
                key=identity,
            )
        )
        project_ref = await self.project_snapshot_ref(request.assessment_project)
        required = [
            *pack_refs,
            project_ref,
            selection.plan_ref,
            *([selection.readiness_ref] if selection.readiness_ref else []),
        ]

        async def dependencies():
            return [
                ArtifactDependency(
                    ref, await self.digest(ref), True, "security.plan-dependency"
                )
                for ref in dict.fromkeys(required)
            ]

        await self.seal(root, dependencies)
        return root, identity, plan

    async def prepare_plan_run(self, request):
        """Bind this conclusion to a retained plan and its jobs' outcomes.

        Returns the request with the readable job reports as retained
        evidence, and the pending plan run that ``finish_plan_run`` records
        once the retained-report owner has validated them. Job records are
        agent claims: each cited report is read through the artifact owner,
        and a claim without accepted native evidence is not a completed job.
        """
        selection = request.plan_run
        if selection is None:
            return request, None
        from moonmind.security import security_plan_run as plan_run
        from moonmind.security.security_plan import SecurityPlanError

        _, raw = await self.read(selection.plan_ref)
        if await _proof(self.service, selection.plan_ref, self.access) is None:
            raise ToolFailure(
                "INVALID_INPUT",
                "planRun.planRef is not a retained security plan.",
                False,
            )
        try:
            plan, identity = plan_run.read_plan(raw)
        except SecurityPlanError:
            raise ToolFailure(
                "INVALID_INPUT", "planRun.planRef is not a security plan.", False
            ) from None
        if identity != selection.plan_identity:
            raise ToolFailure(
                "INVALID_INPUT",
                "planRun: the retained plan differs from the reviewed plan identity.",
                False,
            )
        if {(s.pack_id, s.edition) for s in plan.standards} != {
            (p.pack_id, p.edition) for p in request.selected_packs
        }:
            raise ToolFailure(
                "INVALID_INPUT",
                "planRun: frameworkPacks must be the plan's selected standards.",
                False,
            )
        planned = {job.id for job in plan.jobs}
        excluded = {item.job_id for item in selection.excluded}
        records, record_refs, diagnostics = {}, [], []
        artifacts = await self.service.list_for_execution(
            **self.execution, link_type=plan_run.JOB_RECORD_LINK, access=self.access
        )
        # A restarted job step publishes a newer record; the latest one counts.
        # Artifact IDs are time-ordered, which breaks same-instant ties.
        for artifact in sorted(
            artifacts, key=lambda item: (item.created_at, item.artifact_id)
        ):
            if getattr(artifact.status, "value", artifact.status) != "complete":
                continue
            try:
                _, body = await self.read(artifact.artifact_id)
                record = plan_run.parse_job_record(body)
            except (ValueError, ValidationError, ToolFailure):
                diagnostics.append(
                    {"boundary": "plan-run-job-record", "error": "malformed"}
                )
                continue
            if (
                record.plan_identity != identity
                or record.job_id not in planned
                or record.job_id in excluded
            ):
                diagnostics.append(
                    {"boundary": "plan-run-job-record", "error": "not_a_launched_job"}
                )
                continue
            records[record.job_id] = record
            record_refs.append(artifact.artifact_id)
        if any(job.kind in plan_run.TOOL_JOB_KINDS for job in plan.jobs):
            # Agent-free jobs write no record: their workers link summaries to
            # this run, and a summary counts only for the job it was admitted as.
            summaries = []
            linked = await self.service.list_for_execution(
                **self.execution, link_type="output.container-job", access=self.access
            )
            for artifact in sorted(
                linked, key=lambda item: (item.created_at, item.artifact_id)
            ):
                name = str((artifact.metadata_json or {}).get("name") or "")
                if getattr(
                    artifact.status, "value", artifact.status
                ) != "complete" or not name.endswith("-output-summary.json"):
                    continue
                try:
                    _, body = await self.read(artifact.artifact_id)
                    payload = json.loads(body)
                except (ValueError, TemporalArtifactError, ToolFailure):
                    continue
                if isinstance(payload, dict):
                    summaries.append((artifact.artifact_id, payload))
            for job_id, record in plan_run.tool_job_records(
                plan, identity, summaries
            ).items():
                if job_id not in excluded and job_id not in records:
                    records[job_id] = record
        reports = {}
        for record in records.values():
            for ref in record.report_refs:
                try:
                    _, body = await self.read(ref)
                    version = json.loads(body).get("schemaVersion")
                    reports[ref] = (
                        "readable"
                        if version in plan_run.NATIVE_SUMMARY_VERSIONS
                        else "malformed"
                    )
                except (ValueError, AttributeError):
                    reports[ref] = "malformed"
                except (TemporalArtifactError, ToolFailure):
                    reports[ref] = "unavailable"
            # An interpretation is cited only when this conclusion can read it.
            if record.review_ref:
                try:
                    await self.read(record.review_ref)
                    reports[record.review_ref] = "readable"
                except (TemporalArtifactError, ToolFailure):
                    reports[record.review_ref] = "unavailable"

        policy = (
            request.assessment_project.configuration.evidence_processing
            if request.assessment_project is not None
            else None
        )

        def against(statuses):
            return plan_run.plan_against_actual(
                plan,
                plan_ref=selection.plan_ref,
                identity=identity,
                excluded=selection.excluded,
                records=records,
                reports=statuses,
                model_delivery=policy.model_delivery if policy is not None else None,
            )

        report_refs, reports = plan_run.conclusion_reports(against(reports), reports)
        if report_refs:
            request = request.model_copy(
                update={
                    "report_refs": report_refs,
                    "tools": [*request.tools, "retained-report"],
                }
            )
        return request, {
            "against": against,
            "reports": reports,
            "planRef": selection.plan_ref,
            "recordRefs": record_refs,
            "diagnostics": diagnostics,
        }

    async def finish_plan_run(self, pending, rejected_reports):
        """Retain the plan-against-actual record over the evaluated reports.

        A report the retained-report owner refused is not evidence of its
        job, even when its schema version was recognized.
        """
        plan_ref = pending["planRef"]
        actual = pending["against"](
            {**pending["reports"], **{ref: "rejected" for ref in rejected_reports}}
        )
        key = content_key(actual)
        saved = await self.saved(kind="security.plan-run", key=key)
        root = (
            saved[0]
            if saved
            else await self.write(_json(actual), kind="security.plan-run", key=key)
        )

        async def dependencies():
            return [
                ArtifactDependency(
                    plan_ref, await self.digest(plan_ref), True, CITED_PLAN_ROLE
                ),
                *[
                    ArtifactDependency(
                        ref, await self.digest(ref), True, "security.plan-job"
                    )
                    for ref in dict.fromkeys(pending["recordRefs"])
                ],
                # Interpretations stay optional: they never hold native retention.
                *[
                    ArtifactDependency(
                        job["reviewRef"],
                        self.digests[job["reviewRef"]],
                        False,
                        "security.review",
                    )
                    for job in actual["jobs"]
                    if job.get("reviewRef")
                ],
            ]

        await self.seal(root, dependencies)
        return {
            "ref": root,
            "record": actual,
            "diagnostics": pending["diagnostics"],
        }

    async def prepare_methodology_plan(self, request):
        if request.methodology is None:
            return None
        from moonmind.security.framework_packs import load_declared_pack
        from moonmind.security.security_plan import SecurityPlan, read_methodology_plan
        from moonmind.security.web_api_methodology import validate_plan

        _, raw = await self.read(request.methodology.plan_ref)
        plan = read_methodology_plan(raw)
        if isinstance(plan, SecurityPlan):
            # The generalized plan carries no authority; the launch names the
            # rules of engagement the operator reviewed.
            if plan.methodology is None:
                raise ValueError("security plan selects no web/API methodology")
            authority_ref = request.methodology.authority_ref
            if authority_ref is None:
                raise ValueError("methodology.authorityRef is required")
            # Job readiness derived from results stays backed by the same
            # launch's readiness evidence for this plan.
            selection = request.security_plan
            readiness_ref = (
                selection.readiness_ref
                if selection is not None
                and selection.plan_ref == request.methodology.plan_ref
                else None
            )
            plan, packs, pack_refs = await self.load_security_plan(
                request, plan, readiness_ref
            )
            pack = packs[(plan.pack.pack_id, plan.pack.edition)]
            pack_ref = pack_refs[plan.standards.index(plan.pack)]
        else:
            authority_ref = plan.authority_ref
            if not request.scope.equivalent(plan.scope):
                raise ValueError("methodology plan differs from admitted scope")
            pack_ref = plan.pack.artifact_ref
            _, raw = await self.read(pack_ref)
            if hashlib.sha256(raw).hexdigest() != plan.pack.sha256:
                raise ValueError(
                    "methodology pack content differs from selected digest"
                )
            pack = load_declared_pack(
                raw,
                pack_id=plan.pack.pack_id,
                edition=plan.pack.edition,
                revision=plan.pack.revision,
            )
            if pack.distribution != "redistributable":
                raise ValueError(
                    "portable methodology requires redistributable procedures"
                )
            validate_plan(plan, pack, now=datetime.now(UTC))
        # The rules of engagement are retained context, never a new execution
        # grant. Actual methods go through the existing job admission owners.
        await self.read(authority_ref)
        return plan, pack, pack_ref, authority_ref

    async def prepare_methodology(self, request, prepared, summaries):
        from moonmind.security.web_api_methodology import (
            ProcedureResults,
            bind_native_runs,
            compare_methodology,
            evaluate_coverage,
            evidence_refs,
        )

        plan, pack, pack_ref, authority_ref = prepared
        selection = request.methodology
        required = [selection.plan_ref, pack_ref, authority_ref]
        unavailable = []
        checked, total_bytes = set(), 0

        async def read_evidence(ref):
            nonlocal total_bytes
            if ref not in checked:
                _, raw = await self.read(ref)
                total_bytes += len(raw)
                if total_bytes > _MAX_INPUT_BYTES * 2:
                    raise ValueError(
                        "methodology evidence exceeds the aggregate input bound"
                    )
                checked.add(ref)

        # Missing source remains a visible prerequisite gap. It cannot erase
        # other completed procedures or be replaced by clean scanner results.
        for field in ("source_refs", "api_context_refs"):
            readable = []
            for ref in getattr(plan, field):
                try:
                    await read_evidence(ref)
                    readable.append(ref)
                except Exception as exc:
                    unavailable.append(
                        f"{field}: evidence unavailable ({type(exc).__name__})"
                    )
            required.extend(readable)
            # Every declared source is a prerequisite for its review. One
            # readable file cannot silently replace an inaccessible second file.
            plan = plan.with_context(
                **{
                    field: (
                        readable if len(readable) == len(getattr(plan, field)) else []
                    )
                }
            )
        results = None
        if selection.results_ref:
            try:
                _, raw = await self.read(selection.results_ref)
                results = ProcedureResults.model_validate_json(raw)
                if results.plan_ref != selection.plan_ref:
                    raise ValueError("results belong to a different plan")
                required.append(selection.results_ref)
                runs = []
                for run in results.runs:
                    try:
                        for ref in [*run.evidence_refs, *run.native_refs]:
                            await read_evidence(ref)
                        runs.append(run)
                    except Exception as exc:
                        runs.append(
                            run.model_copy(
                                update={
                                    "status": "blocked",
                                    "evidence_refs": [],
                                    "native_report_ref": None,
                                    "native_report_refs": [],
                                    "reason": f"Procedure evidence unavailable ({type(exc).__name__})",
                                }
                            )
                        )
                results = results.model_copy(update={"runs": runs})
            except Exception as exc:
                results = None
                unavailable.append(
                    f"Procedure results unavailable ({type(exc).__name__})"
                )
        if results is not None:
            # Derive from the retained native bytes even when a saved scan
            # predates methodology reporting. Completed scanning is reusable.
            summaries = [dict(row) for row in summaries]
            for summary in summaries:
                if summary["scanner"] == "zap":
                    _, raw = await self.read(summary["summaryRef"])
                    native = WebAssessmentSummary.model_validate_json(raw)
                    summary["methodologyOutcome"] = (
                        "finding" if native.findings else "clear"
                    )
                    summary["methodologyRoutes"] = [
                        route.split(" ", 1)[-1]
                        for route in native.coverage.tested_routes
                    ]
                    summary["methodologyIdentity"] = (
                        native.admission.identity.name
                        if native.admission.identity is not None
                        else "anonymous"
                    )
                    summary["configurationRef"] = (
                        _web_observation(
                            request, native, summary["summaryRef"], datetime.now(UTC)
                        )
                        .coverage[0]
                        .config_ref
                    )
            results = bind_native_runs(plan, pack, results, summaries)
        report = evaluate_coverage(plan, pack, results, plan_ref=selection.plan_ref)
        report["limitations"].extend(unavailable)
        report["resultsRef"] = selection.results_ref
        baseline_ref = None
        if selection.baseline_ref:
            try:
                _, raw = await self.read(selection.baseline_ref)
                previous = json.loads(raw)
                if (
                    previous.get("schemaVersion") != report["schemaVersion"]
                    or await _proof(self.service, selection.baseline_ref, self.access)
                    is None
                ):
                    raise ValueError(
                        "methodology baseline must be a sealed coverage report"
                    )
                report["retest"] = compare_methodology(previous, report)
                baseline_ref = selection.baseline_ref
                report["baselineRef"] = baseline_ref
            except Exception as exc:
                report["retest"] = {"status": "baseline_unavailable"}
                report["limitations"].append(
                    f"Retest baseline unavailable ({type(exc).__name__})"
                )
        required += evidence_refs(
            plan, results, pack_ref=pack_ref, authority_ref=authority_ref
        )
        key = content_key(report)
        saved = await self.saved(kind="security.web-api-coverage", key=key)
        root = (
            saved[0]
            if saved
            else await self.write(
                _json(report), kind="security.web-api-coverage", key=key
            )
        )

        async def dependencies():
            entries = [
                ArtifactDependency(
                    ref, await self.digest(ref), True, "security.methodology-evidence"
                )
                for ref in dict.fromkeys(required)
            ]
            if baseline_ref:
                entries.append(
                    ArtifactDependency(
                        baseline_ref,
                        await self.digest(baseline_ref),
                        True,
                        BASELINE_ROLE,
                    )
                )
            return entries

        await self.seal(root, dependencies)
        return root, report

    async def execute(self, request: AssessmentRequest) -> ToolResult:
        request, plan_run = await self.prepare_plan_run(request)
        security_plan = await self.prepare_security_plan(request)
        methodology_plan = await self.prepare_methodology_plan(request)
        request, framework_pack_context = await self.prepare_framework_pack(request)
        change_control = None
        if request.github_change_control is not None:
            from moonmind.workflows.adapters.github_service import GitHubService

            root, review_ref, report = await GitHubService().read_change_control(
                request.github_change_control, execution=self
            )
            change_control = {
                "evidenceRef": root,
                "reviewEvidenceRef": review_ref,
                **{
                    key: report[key]
                    for key in (
                        "populationRef",
                        "sampleRef",
                        "coverageStatus",
                        "counts",
                        "limitations",
                        "controlOperation",
                    )
                },
            }
        identity = None
        if request.identity_lifecycle is not None:
            from moonmind.security.okta_evidence import collect_identity

            try:
                root, review_ref, report = await collect_identity(
                    self, request.identity_lifecycle
                )
            except (ValueError, TypeError):
                raise ToolFailure(
                    "INVALID_INPUT",
                    "Invalid identity evidence inputs or egress admission.",
                    False,
                ) from None
            identity = {
                "evidenceRef": root,
                "reviewEvidenceRef": review_ref,
                "counts": report["counts"],
                "limitations": report["limitations"],
                "controlOperation": "not_established",
            }
        collected = [
            *([identity["reviewEvidenceRef"]] if identity else []),
            *([change_control["reviewEvidenceRef"]] if change_control else []),
        ]
        if collected and any(pack.get("readiness") for pack in framework_pack_context):
            # Readiness packs judge this assessment's review evidence too.
            request, framework_pack_context = await self.prepare_framework_pack(
                request, collected_evidence_refs=collected
            )
        now = datetime.now(UTC)
        refs = [*request.report_refs]
        if request.inventory_ref:
            refs += [request.inventory_ref, request.feed_ref]
        inputs = {ref: await self.read(ref) for ref in dict.fromkeys(refs)}
        baseline = None
        baseline_unavailable = False
        # Evidence identities the baseline's own seal already verified.
        history: dict[str, str] = {}
        diagnostics = []
        scan_diagnostics = []
        product_baseline = None
        product_baseline_error = None
        product_refs = []
        if request.product_baseline_ref:
            try:
                _, raw = await self.read(request.product_baseline_ref)
                product_refs.append(request.product_baseline_ref)
                product_baseline = ProductBaseline.model_validate_json(raw)
                if product_baseline.product not in request.scope.assets:
                    raise ValueError("product baseline outside admitted scope")
                product_refs += await self.product_evidence(
                    [
                        *product_baseline.components,
                        *[
                            change.component
                            for change in product_baseline.approved_changes
                        ],
                    ],
                    [
                        *product_baseline.records,
                        *[
                            change.record
                            for change in product_baseline.approved_changes
                        ],
                    ],
                )
            except (
                TemporalArtifactNotFoundError,
                TemporalArtifactAuthorizationError,
                TemporalArtifactStateError,
                TemporalArtifactValidationError,
                TemporalArtifactStorageAccessError,
                TemporalArtifactUnavailableError,
                ValidationError,
                ValueError,
            ) as exc:
                product_baseline = None
                product_baseline_error = f"Selected product baseline is unavailable or invalid: {type(exc).__name__}. Approval is Unverified."
                diagnostics.append(
                    {"boundary": "product-baseline", "error": type(exc).__name__}
                )
        if request.baseline_ref:
            try:
                artifact, raw = await self.read(request.baseline_ref)
                parsed = Comparison.model_validate_json(raw).model_dump(
                    mode="json", by_alias=True
                )
                # Admission consumes the baseline's seal rather than rediscovering
                # its references; expired or corrupt bytes are not a baseline.
                proof = await _proof(self.service, request.baseline_ref, self.access)
                if proof is None:
                    # An unsealed baseline gets lifecycle backfill's schema-aware
                    # seal first. No seal is an unverified history, not an
                    # empty one, so a baseline that cannot be sealed is
                    # unavailable.
                    await self.service.seal_admitted_assessment_root(
                        root_artifact_id=request.baseline_ref, access=self.access
                    )
                    proof = await _proof(
                        self.service, request.baseline_ref, self.access
                    )
                history = {
                    entry.artifact_id: entry.sha256 for entry in proof if entry.required
                }
                history[request.baseline_ref] = self.digests[request.baseline_ref]
                # This execution admitted the baseline, so its seal may verify
                # the history that seal certified, which a later occurrence in
                # another workflow cannot read. Ordinary reads stay unchanged.
                self.seal_access = self.access._with_verified_inputs(history)
                baseline = parsed
            except (
                TemporalArtifactNotFoundError,
                TemporalArtifactAuthorizationError,
                TemporalArtifactStateError,
                TemporalArtifactValidationError,
                ValidationError,
                ValueError,
            ) as exc:
                history = {}
                baseline_unavailable = True
                diagnostics.append(
                    {"boundary": "baseline", "error": type(exc).__name__}
                )
        decisions = []
        if request.decisions_ref:
            _, raw = await self.read(request.decisions_ref)
            # A malformed disposition cannot silently drop existing triage.
            decisions = [
                TriageDecision.model_validate(item) for item in json.loads(raw)
            ]
        # A supplied decision is admitted only with artifact evidence readable
        # now; the comparison seals these exact bytes. Carried decisions use
        # history.
        decision_evidence = list(
            dict.fromkeys(
                _artifact_refs(ref for item in decisions for ref in item.evidence_refs)
            )
        )
        for ref in decision_evidence:
            await self.digest(ref)
        work_identity = {
            "scope": request.scope.model_dump(mode="json"),
            "tools": request.tools,
            "inputs": {
                ref: hashlib.sha256(body).hexdigest()
                for ref, (_, body) in inputs.items()
            },
        }
        if request.github_alerts is not None:
            # Live alerts are reread by each execution; only this execution's
            # retries reuse its saved import, with the same admitted request.
            work_identity["githubAlerts"] = {
                "request": request.github_alerts.model_dump(mode="json"),
                "execution": self.execution,
            }
        if identity:
            work_identity["identityEvidence"] = identity["evidenceRef"]
        if change_control:
            work_identity["githubChangeEvidence"] = change_control["evidenceRef"]
        scan_key = content_key(work_identity)
        saved = await self.saved(kind="security.scan", key=scan_key)
        if saved:
            await self.revalidate_game_math_inputs(inputs)
            scan_ref, work = saved
            rejected_reports = work.get("rejectedReports", [])
            observation = Observation.model_validate(work["observation"])
            await self.seal(
                scan_ref, lambda: self._scan_dependencies(refs, work, history)
            )
        else:
            observations = []
            product_scan_refs = []
            outcomes = []
            scanner_summaries = []
            rejected_reports = []
            # Exported rule sets and live inventories, compared after all reports.
            network_entries, inventory_summaries = [], []
            github_alerts = None
            if (
                baseline
                and baseline["observation"]["provenance"].get("assessmentWork")
                == scan_key
                # A plan run records which job reports were accepted, so its
                # reports are always validated by this execution.
                and plan_run is None
            ):
                await self.revalidate_game_math_inputs(inputs)
                # Duplicate feed delivery may reference the previous occurrence's
                # authorized baseline, so no scanner computation is repeated.
                observations.append(Observation.model_validate(baseline["observation"]))
                outcomes.append("retained_completed_work")
            else:
                if "inventory-feed" in request.tools:
                    try:
                        inventory = Inventory.model_validate_json(
                            inputs[request.inventory_ref][1]
                        )
                        feed = AdvisoryFeed.model_validate_json(
                            inputs[request.feed_ref][1]
                        )
                        observations.append(observe_inventory(request, inventory, feed))
                        outcomes.append(inventory.status)
                    except (ValidationError, ValueError) as exc:
                        scan_diagnostics.append(
                            {"boundary": "inventory-feed", "error": type(exc).__name__}
                        )
                for ref in dict.fromkeys(request.report_refs):
                    metadata, raw = inputs[ref]
                    try:
                        payload = json.loads(raw)
                        if payload.get("schemaVersion") == "repository-scanner/v1":
                            native_summary = ScannerSummary.model_validate(payload)
                            # References are authorized through the existing
                            # artifact owner before they reach a report/model.
                            total = 0
                            for native_ref in native_summary.native_refs.values():
                                _, body = await self.read(native_ref)
                                total += len(body)
                                if total > _MAX_INPUT_BYTES * 2:
                                    raise ValueError(
                                        "scanner evidence exceeds input bound"
                                    )
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _scanner_observation(
                                request, native_summary, ref, observed_at
                            )
                            scanner_summaries.append(
                                {
                                    "scanner": native_summary.scanner,
                                    "summaryRef": ref,
                                    "nativeRefs": native_summary.native_refs,
                                    "coverage": observation.coverage[0].status,
                                    "execution": {
                                        mode: row.execution
                                        for mode, row in native_summary.results.items()
                                    },
                                    "limitations": sorted(
                                        set(native_summary.limitations)
                                        | {
                                            limit
                                            for row in native_summary.results.values()
                                            for limit in row.limitations
                                        }
                                        | (
                                            {observation.provenance["findingLimit"]}
                                            if "findingLimit" in observation.provenance
                                            else set()
                                        )
                                    ),
                                    "verification": native_summary.verification,
                                }
                            )
                        elif payload.get("schemaVersion") == "image-assessment/v1":
                            image_summary = ImageAssessmentSummary.model_validate(
                                payload
                            )
                            if image_summary.native_ref:
                                await self.read(image_summary.native_ref)
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _image_observation(
                                request, image_summary, ref, observed_at
                            )
                            scanner_summaries.append(
                                {
                                    "scanner": "trivy",
                                    "target": (
                                        image_summary.subject.asset
                                        if image_summary.subject
                                        else "unavailable"
                                    ),
                                    "summaryRef": ref,
                                    "nativeRefs": (
                                        {"report": image_summary.native_ref}
                                        if image_summary.native_ref
                                        else {}
                                    ),
                                    "coverage": observation.coverage[0].status,
                                    "execution": {
                                        "report": image_summary.result.execution
                                    },
                                    "limitations": sorted(
                                        set(image_summary.limitations)
                                        | set(image_summary.result.limitations)
                                    ),
                                    "verification": image_summary.verification,
                                    "interpretation": image_summary.interpretation,
                                }
                            )
                        elif payload.get("schemaVersion") == "endpoint-assessment/v1":
                            endpoint_summary = EndpointAssessmentSummary.model_validate(
                                payload
                            )
                            if endpoint_summary.native_ref is None:
                                raise ValueError("endpoint results unavailable")
                            _, native_body = await self.read(
                                endpoint_summary.native_ref
                            )
                            endpoint_summary = verify_endpoint_summary(
                                endpoint_summary, native_body
                            )
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _endpoint_observation(
                                request, endpoint_summary, ref, observed_at
                            )
                            scanner_summaries.append(
                                _endpoint_entry(endpoint_summary, ref, observation)
                            )
                        elif payload.get("schemaVersion") == "service-inventory/v1":
                            inventory_summary = ServiceInventorySummary.model_validate(
                                payload
                            )
                            native_body = attestation_body = None
                            native_refs = {}
                            if inventory_summary.evidence_ref != "unavailable":
                                _, native_body = await self.read(
                                    inventory_summary.evidence_ref
                                )
                                native_refs["execution"] = (
                                    inventory_summary.evidence_ref
                                )
                            if inventory_summary.attestation_ref:
                                _, attestation_body = await self.read(
                                    inventory_summary.attestation_ref
                                )
                                native_refs["attestation"] = (
                                    inventory_summary.attestation_ref
                                )
                            inventory_summary = _verify_service_inventory_report(
                                inventory_summary, native_body, attestation_body
                            )
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _service_inventory_observation(
                                request, inventory_summary, ref, observed_at
                            )
                            inventory_summaries.append(inventory_summary)
                            scanner_summaries.append(
                                {
                                    "scanner": "service-inventory",
                                    "summaryRef": ref,
                                    "nativeRefs": native_refs,
                                    "coverage": inventory_summary.status,
                                    "execution": {
                                        "jobState": inventory_summary.job_state,
                                        "stopReason": inventory_summary.stop_reason,
                                        "endpoints": [
                                            endpoint.model_dump(
                                                mode="json", by_alias=True
                                            )
                                            for endpoint in inventory_summary.endpoints
                                        ],
                                    },
                                    "missingEndpoints": [
                                        endpoint.authority
                                        for endpoint in inventory_summary.endpoints
                                        if endpoint.reachability == "untested"
                                    ],
                                    "reducedCoverage": inventory_summary.status
                                    != "complete",
                                    "limitations": list(inventory_summary.limitations),
                                    "verification": (
                                        "observed"
                                        if native_body is not None
                                        else "unverified"
                                    ),
                                    "attribution": "Per-endpoint outcomes are fixed-runner observations; the gateway independently attests aggregate bounds, not each endpoint outcome.",
                                    "interpretation": inventory_summary.interpretation,
                                }
                            )
                        elif payload.get("schemaVersion") == "network-config/v1":
                            network_summary = NetworkConfigSummary.model_validate(
                                payload
                            )
                            native, network_refs = None, {}
                            if network_summary.native_ref != "unavailable":
                                _, native_body = await self.read(
                                    network_summary.native_ref
                                )
                                native = json.loads(native_body)
                                network_refs["answers"] = network_summary.native_ref
                            sanitized = {}
                            for row in network_summary.files:
                                if row.sanitized_ref:
                                    _, body = await self.read(row.sanitized_ref)
                                    sanitized[row.file_name] = body
                                    network_refs[row.file_name] = row.sanitized_ref
                            network_summary = verify_retained_summary(
                                network_summary, native, sanitized
                            )
                            observation = _network_config_observation(
                                request, network_summary, ref
                            )
                            entry = {
                                "scanner": "batfish",
                                "summaryRef": ref,
                                "nativeRefs": network_refs,
                                "coverage": network_summary.status,
                                "execution": {
                                    "checks": list(network_summary.checks),
                                    "findings": len(network_summary.findings),
                                    "analyzer": network_summary.analyzer,
                                },
                                "files": report_files(network_summary),
                                "gaps": [
                                    gap.model_dump(mode="json", by_alias=True)
                                    for gap in network_summary.gaps
                                ],
                                "limitations": sorted(
                                    {gap.code for gap in network_summary.gaps}
                                ),
                                "verification": "recomputed_from_retained_evidence",
                                "interpretation": network_summary.interpretation,
                                "provenance": network_summary.provenance,
                                "qualification": network_summary.qualification,
                                "sensitivity": network_summary.sensitivity,
                            }
                            scanner_summaries.append(entry)
                            network_entries.append((ref, network_summary, entry))
                        elif payload.get("schemaVersion") == "dns-assessment/v1":
                            dns_summary = DNSAssessmentSummary.model_validate(payload)
                            _, native_body = await self.read(dns_summary.evidence_ref)
                            dns_summary = _verify_dns_report(dns_summary, native_body)
                            observation = _dns_observation(request, dns_summary, ref)
                            scanner_summaries.append(
                                {
                                    "scanner": "dns",
                                    "summaryRef": ref,
                                    "nativeRefs": {
                                        "execution": dns_summary.evidence_ref
                                    },
                                    "coverage": dns_summary.status,
                                    "execution": dns_summary.execution.model_dump(
                                        mode="json", by_alias=True
                                    ),
                                    "checks": [
                                        check.model_dump(mode="json", by_alias=True)
                                        for check in dns_summary.checks
                                    ],
                                    "coveredQuestions": [
                                        q.model_dump(mode="json", by_alias=True)
                                        for q in dns_summary.covered_questions
                                    ],
                                    "uncoveredQuestions": [
                                        q.model_dump(mode="json", by_alias=True)
                                        for q in dns_summary.uncovered_questions
                                    ],
                                    "coverageExpiresAt": (
                                        dns_summary.coverage_expires_at.isoformat()
                                        if dns_summary.coverage_expires_at
                                        else None
                                    ),
                                    "limitations": sorted(
                                        {
                                            check.code
                                            for check in dns_summary.checks
                                            if check.status
                                            in {"incomplete", "unsupported"}
                                        }
                                    ),
                                    "verification": "resolver_observation",
                                    "interpretation": dns_summary.interpretation,
                                }
                            )
                        elif payload.get("schemaVersion") == "tls-assessment/v1":
                            tls_summary = TLSAssessmentSummary.model_validate(payload)
                            # Recompute normalized findings and identity from the retained
                            # native bytes, not editable summary assertions.
                            native = {}
                            if tls_summary.evidence_ref != "unavailable":
                                _, native_body = await self.read(
                                    tls_summary.evidence_ref
                                )
                                native = json.loads(native_body)
                            normalized = summarize_tls_assessment(
                                TLSAssessment.model_validate(tls_summary.settings),
                                native,
                                tls_summary.evidence_ref,
                                resolution=tls_summary.resolution,
                            )
                            if (
                                normalized.comparison_key != tls_summary.comparison_key
                                or normalized.findings != tls_summary.findings
                                or normalized.origin != tls_summary.origin
                                or normalized.execution != tls_summary.execution
                                or normalized.unperformed_checks
                                != tls_summary.unperformed_checks
                            ):
                                raise ValueError(
                                    "TLS summary differs from retained evidence"
                                )
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _tls_observation(
                                request, tls_summary, ref, observed_at
                            )
                            scanner_summaries.append(
                                {
                                    "scanner": "openssl",
                                    "target": tls_summary.origin,
                                    "summaryRef": ref,
                                    "nativeRefs": (
                                        {"execution": tls_summary.evidence_ref}
                                        if tls_summary.evidence_ref != "unavailable"
                                        else {}
                                    ),
                                    "coverage": "partial",
                                    "execution": {
                                        "probes": [
                                            {
                                                k: p[k]
                                                for k in (
                                                    "protocol",
                                                    "cipher",
                                                    "status",
                                                    "trustResult",
                                                )
                                            }
                                            for p in tls_summary.execution.get(
                                                "probes", []
                                            )
                                        ],
                                        "unperformedChecks": tls_summary.unperformed_checks,
                                        "errors": tls_summary.execution.get(
                                            "errors", []
                                        ),
                                    },
                                    "limitations": sorted(tls_summary.limitations),
                                    "unperformedChecks": tls_summary.unperformed_checks,
                                    "verification": (
                                        "observed"
                                        if tls_summary.execution
                                        else "unverified"
                                    ),
                                    "interpretation": tls_summary.interpretation,
                                }
                            )
                        elif payload.get("schemaVersion") == "web-assessment/v1":
                            web_summary = WebAssessmentSummary.model_validate(payload)
                            web_native_refs = {"report": web_summary.native_ref}
                            if web_summary.admission.mode == "known-issues":
                                web_native_refs.update(
                                    messages=web_summary.messages_ref,
                                    plan=web_summary.plan_ref,
                                )
                            web_native_refs = {
                                key: value
                                for key, value in web_native_refs.items()
                                if value
                            }
                            for native_ref in web_native_refs.values():
                                await self.read(native_ref)
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _web_observation(
                                request, web_summary, ref, observed_at
                            )
                            scanner_summaries.append(
                                {
                                    "scanner": "zap",
                                    "target": web_summary.admission.origin,
                                    "summaryRef": ref,
                                    "nativeRefs": web_native_refs,
                                    "coverage": observation.coverage[0].status,
                                    "execution": {
                                        "report": web_summary.result.execution
                                    },
                                    "limitations": sorted(web_summary.limitations),
                                    "verification": web_summary.verification,
                                    "interpretation": web_summary.interpretation,
                                }
                            )
                        elif payload.get("schemaVersion") == "cloud-posture/v1":
                            cloud_summary = CloudAssessmentSummary.model_validate(
                                payload
                            )
                            if cloud_summary.native_ref:
                                await self.read(cloud_summary.native_ref)
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _cloud_observation(
                                request, cloud_summary, ref, observed_at
                            )
                            scanner_summaries.append(
                                {
                                    "scanner": "prowler",
                                    "target": observation.provenance["cloudAccount"],
                                    "summaryRef": ref,
                                    "nativeRefs": (
                                        {"report": cloud_summary.native_ref}
                                        if cloud_summary.native_ref
                                        else {}
                                    ),
                                    "coverage": observation.coverage[0].status,
                                    "outcome": cloud_summary.outcome,
                                    "execution": {
                                        "report": cloud_summary.result.execution
                                    },
                                    "limitations": sorted(cloud_summary.limitations),
                                    "verification": cloud_summary.verification,
                                    "interpretation": cloud_summary.interpretation,
                                    "checkEvidenceRef": ref,
                                    "checkEvidenceCount": len(
                                        cloud_summary.check_evidence or []
                                    ),
                                    "controlEvidenceLimitations": _cloud_control_evidence(
                                        cloud_summary
                                    )[
                                        0
                                    ],
                                    "effectiveConfiguration": cloud_summary.admission.model_dump(
                                        mode="json", by_alias=True
                                    ),
                                }
                            )
                        elif payload.get("schemaVersion") == "game-math-assessment/v1":
                            game_summary = GameMathAssessment.model_validate(payload)
                            game_verified = False
                            game_refs = {"assessment": ref}
                            if game_summary.job is not None:
                                from moonmind.security.game_math_evidence import (
                                    comparison_basis,
                                    verify_inputs,
                                )

                                game_refs, game_bodies = await self.game_math_inputs(
                                    ref, game_summary
                                )
                                game_verified = await asyncio.to_thread(
                                    verify_inputs, game_summary, game_bodies
                                )
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _game_math_observation(
                                request,
                                game_summary,
                                ref,
                                observed_at,
                                verified=game_verified,
                                case_basis=comparison_basis(game_bodies)
                                if game_verified
                                else None,
                            )
                            simulation = game_summary.simulation
                            scanner_summaries.append(
                                {
                                    "scanner": "game-math",
                                    "target": game_summary.game_ref,
                                    "summaryRef": ref,
                                    "nativeRefs": game_refs,
                                    "inputVerification": "reproduced"
                                    if game_verified
                                    else "unverified",
                                    "coverage": observation.coverage[0].status,
                                    "outcome": game_summary.outcome,
                                    "execution": {
                                        "simulation": (
                                            simulation.stop_reason or simulation.status
                                            if simulation
                                            else "not_requested"
                                        )
                                    },
                                    "limitations": sorted(
                                        {*game_summary.limitations,
                                         *(["input_replay_limit_exceeded"]
                                           if game_summary.job and not game_verified else [])}
                                    ),
                                    "verification": game_summary.certification,
                                }
                            )
                        elif (
                            payload.get("schemaVersion")
                            == "application-access-report/v1"
                        ):
                            access_summary = ApplicationAccessReport.model_validate(
                                payload
                            )
                            if access_summary.job is None:
                                raise ValueError(
                                    "application access job inputs unavailable"
                                )
                            try:
                                _, spec_body = await self.read(
                                    access_summary.job.input_refs["spec"]
                                )
                                _, capture_body = await self.read(
                                    access_summary.job.input_refs["capture"]
                                )
                            except TemporalArtifactNotFoundError as exc:
                                raise ValueError(
                                    "application access input evidence unavailable"
                                ) from exc
                            access_spec, access_capture = (
                                _verify_application_access_report(
                                    access_summary, spec_body, capture_body
                                )
                            )
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _application_access_observation(
                                request,
                                access_summary,
                                access_spec,
                                access_capture,
                                ref,
                                observed_at,
                            )
                            scanner_summaries.append(
                                {
                                    "scanner": "application-access",
                                    "cases": [
                                        {
                                            "caseRef": row.case_ref,
                                            "identityRef": row.identity_ref,
                                            "resourceRef": row.resource_ref,
                                            "expected": row.expected,
                                            "observed": row.access.observed,
                                            "authenticationState": row.authentication_state,
                                            "outcome": row.outcome,
                                            "coverage": row.coverage,
                                            "reasons": row.reasons,
                                            "request": {
                                                "method": case.request.method,
                                                "path": case.request.path,
                                                **(
                                                    {
                                                        "protocol": case.request.protocol,
                                                        "messageType": case.request.message_type,
                                                        "effect": case.request.effect,
                                                        "realtimeCaseRef": case.request.realtime_case_ref,
                                                    }
                                                    if case.request.realtime_case_ref
                                                    is not None
                                                    else {}
                                                ),
                                            },
                                        }
                                        for row, case in zip(
                                            access_summary.cases, access_spec.cases
                                        )
                                    ],
                                    "target": access_capture.scope.web.origin,
                                    "summaryRef": ref,
                                    "nativeRefs": {
                                        "assessment": ref,
                                        **access_summary.job.input_refs,
                                    },
                                    "coverage": access_summary.status,
                                    "outcome": access_summary.outcome,
                                    "execution": {
                                        "cases": access_capture.stop_reason
                                        or access_capture.status
                                    },
                                    "limitations": sorted(access_summary.limitations),
                                    "verification": access_summary.verification,
                                    "specDigest": access_summary.spec_digest,
                                    "inputDigests": access_summary.input_digests,
                                }
                            )
                        elif payload.get("schemaVersion") == "rgs-assessment/v1":
                            rgs_summary = RgsAssessment.model_validate(payload)
                            if rgs_summary.job:
                                for input_ref in rgs_summary.job.input_refs.values():
                                    await self.read(input_ref)
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _rgs_observation(
                                request, rgs_summary, ref, observed_at
                            )
                            scanner_summaries.append(
                                {
                                    "scanner": "rgs-scenarios",
                                    "target": rgs_summary.game_ref,
                                    "summaryRef": ref,
                                    "nativeRefs": {
                                        "assessment": ref,
                                        **(
                                            rgs_summary.job.input_refs
                                            if rgs_summary.job
                                            else {}
                                        ),
                                    },
                                    "coverage": observation.coverage[0].status,
                                    "outcome": rgs_summary.outcome,
                                    "execution": {
                                        "scenarios": rgs_summary.stop_reason
                                        or rgs_summary.status
                                    },
                                    "limitations": sorted(
                                        {
                                            *rgs_summary.limitations,
                                            *(
                                                ["finding_import_limit"]
                                                if "rgsFindingsOmitted"
                                                in observation.provenance
                                                else []
                                            ),
                                        }
                                    ),
                                    "verification": rgs_summary.verification,
                                    "specDigest": rgs_summary.spec_digest,
                                    "inputDigests": rgs_summary.input_digests,
                                    "retest": rgs_summary.retest,
                                }
                            )
                        elif payload.get("schemaVersion") == "rng-assessment/v1":
                            rng_summary = RngAssessment.model_validate(payload)
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _rng_observation(
                                request, rng_summary, ref, observed_at
                            )
                            scanner_summaries.append(
                                {
                                    "scanner": "rng",
                                    "target": rng_summary.game_ref,
                                    "summaryRef": ref,
                                    "nativeRefs": {"assessment": ref},
                                    "coverage": (
                                        "complete"
                                        if all(
                                            c.status == "complete"
                                            for c in observation.coverage
                                        )
                                        else "partial"
                                    ),
                                    "outcome": rng_summary.outcome,
                                    "execution": {
                                        name: run.stop_reason or run.status
                                        for name, run in (
                                            ("raw", rng_summary.raw),
                                            ("mapped", rng_summary.mapped),
                                        )
                                        if run
                                    },
                                    "implementationReview": [
                                        r.model_dump(mode="json", by_alias=True)
                                        for r in rng_summary.implementation_review
                                    ],
                                    "statisticalFindings": {
                                        name: run.model_dump(mode="json", by_alias=True)
                                        for name, run in (
                                            ("raw", rng_summary.raw),
                                            ("mapped", rng_summary.mapped),
                                        )
                                        if run
                                    },
                                    "externalClaims": [
                                        r.model_dump(mode="json", by_alias=True)
                                        for r in rng_summary.external_claims
                                    ],
                                    "cryptographicSecurity": rng_summary.cryptographic_security,
                                    "gameFairness": rng_summary.game_fairness,
                                    "limitations": sorted(rng_summary.limitations),
                                    "verification": rng_summary.certification,
                                    "interpretation": rng_summary.interpretation,
                                }
                            )
                        elif payload.get("toolRef") == PASSIVE_SCAN_TOOL_REF:
                            observed_at = metadata.created_at
                            if observed_at.tzinfo is None:
                                observed_at = observed_at.replace(tzinfo=UTC)
                            observation = _passive_observation(
                                request, ref, raw, observed_at
                            )
                        else:
                            observation = Observation.model_validate(payload)
                        if not request.scope.equivalent(observation.scope):
                            raise ValueError(
                                "report scope differs from admitted assessment scope"
                            )
                        if observation.deployment:
                            product_scan_refs += await self.product_evidence(
                                observation.deployment.components
                            )
                        observations.append(observation)
                        outcomes.append(
                            "complete" if observation.complete(now) else "incomplete"
                        )
                    except (ValidationError, ValueError, AttributeError) as exc:
                        rejected_reports.append(ref)
                        scan_diagnostics.append(
                            {"boundary": "retained-report", "error": type(exc).__name__}
                        )
                _compose_network_evidence(
                    network_entries, inventory_summaries, observations
                )
                if request.github_alerts is not None:
                    github_alerts = await self._import_github_alerts(
                        request, observations, scan_key
                    )
                    outcomes.append(github_alerts["outcome"])
                    # The live import is observed after this execution began.
                    now = datetime.now(UTC)
            coverage = [
                row for observation in observations for row in observation.coverage
            ]
            coverage_windows = [
                window
                for item in observations
                for window in (
                    item.coverage_windows
                    or [
                        (
                            None
                            if item.provenance.get("assessmentWork")
                            else CoverageWindow(
                                observed_at=item.observed_at, expires_at=item.expires_at
                            )
                        )
                    ]
                    * len(item.coverage)
                )
            ]
            findings_by_id = {}
            for item in observations:
                for finding in item.findings:
                    previous = findings_by_id.get(finding.finding_id)
                    if previous is not None:
                        evidence_refs = list(
                            dict.fromkeys(
                                [*previous.evidence_refs, *finding.evidence_refs]
                            )
                        )
                        if len(evidence_refs) > 64:
                            # The bounded input refs retain every original
                            # report's evidence without copying an unbounded union.
                            evidence_refs = list(dict.fromkeys(refs))
                        finding = Finding.model_validate(
                            {
                                **finding.model_dump(),
                                "evidence_refs": evidence_refs,
                            }
                        )
                    findings_by_id[finding.finding_id] = finding
            closures = {}
            for item in observations:
                for finding_id, closure in item.upstream_closed.items():
                    closures.setdefault(finding_id, set()).add(closure)
            # A finding another source still reports, or that sources close
            # differently, is not closed upstream.
            upstream_closed = {
                finding_id: next(iter(states))
                for finding_id, states in closures.items()
                if len(states) == 1 and finding_id not in findings_by_id
            }
            if scan_diagnostics or not observations:
                coverage_windows.append(None)
                coverage.append(
                    Coverage(
                        source="unavailable",
                        tool=TOOL_NAME,
                        assets=request.scope.assets,
                        rule_ids=[],
                        status="failed",
                        config_ref=scan_key,
                    )
                )
            deployments = {
                content_key(item.deployment.model_dump(mode="json")): item.deployment
                for item in observations
                if item.deployment is not None
            }
            if len(deployments) > 1:
                raise ToolFailure(
                    "INVALID_INPUT",
                    "Conflicting deployment observations require separate assessments.",
                    False,
                )
            observation = Observation(
                scope=request.scope,
                observed_at=max(
                    (item.observed_at for item in observations), default=now
                ),
                expires_at=min((item.expires_at for item in observations), default=now),
                findings=list(findings_by_id.values()),
                coverage=coverage,
                coverage_windows=coverage_windows,
                upstream_closed=upstream_closed,
                deployment=next(iter(deployments.values()), None),
                provenance={
                    **{f"input{index}": ref for index, ref in enumerate(refs)},
                    **{
                        key: value
                        for item in observations
                        for key, value in item.provenance.items()
                    },
                    "assessmentWork": scan_key,
                },
            )
            work = {
                "observation": observation.model_dump(mode="json", by_alias=True),
                "scanOutcome": (
                    "completed" if observation.complete(now) else "incomplete"
                ),
                "originalOutcomes": outcomes,
                "diagnostics": scan_diagnostics,
                "scannerSummaries": scanner_summaries,
                "productEvidenceRefs": list(dict.fromkeys(product_scan_refs)),
            }
            if github_alerts is not None:
                work["githubAlerts"] = github_alerts["projection"]
            if rejected_reports:
                work["rejectedReports"] = rejected_reports
            scan_ref = await self.write(_json(work), kind="security.scan", key=scan_key)
            await self.seal(
                scan_ref, lambda: self._scan_dependencies(refs, work, history)
            )
        if plan_run is not None:
            plan_run = await self.finish_plan_run(plan_run, rejected_reports)
        comparison = compare_observations(
            observation,
            baseline,
            decisions=decisions,
            now=now,
            baseline_unavailable=baseline_unavailable,
            baseline_ref=request.baseline_ref,
            product_baseline=product_baseline,
            product_baseline_ref=request.product_baseline_ref,
            product_baseline_error=product_baseline_error,
        )
        if comparison["productComparison"] is not None:
            comparison["productComparison"]["evidenceRefs"] = list(
                dict.fromkeys(product_refs)
            )
        comparison["baselineRef"] = request.baseline_ref
        comparison["scanRef"] = scan_ref
        report_key = content_key(
            [scan_key, request.baseline_ref, request.decisions_ref, comparison]
        )
        saved_comparison = await self.saved(kind="security.comparison", key=report_key)
        comparison_ref = (
            saved_comparison[0]
            if saved_comparison
            else await self.write(
                _json(comparison),
                kind="security.comparison",
                key=report_key,
            )
        )

        async def comparison_dependencies():
            entries = [
                ArtifactDependency(
                    scan_ref, await self.digest(scan_ref), True, "security.scan"
                ),
                *_history_evidence(_comparison_citations(comparison), history),
                *(
                    ArtifactDependency(
                        ref, self.digests[ref], True, "security.evidence"
                    )
                    for ref in decision_evidence
                ),
                *(
                    ArtifactDependency(
                        ref, self.digests[ref], True, "security.product-evidence"
                    )
                    for ref in dict.fromkeys(product_refs)
                ),
            ]
            if request.decisions_ref:
                entries.append(
                    ArtifactDependency(
                        request.decisions_ref,
                        self.digests[request.decisions_ref],
                        True,
                        "security.decisions",
                    )
                )
            if baseline is not None:
                entries.append(
                    ArtifactDependency(
                        request.baseline_ref,
                        history[request.baseline_ref],
                        True,
                        BASELINE_ROLE,
                    )
                )
            return entries

        await self.seal(comparison_ref, comparison_dependencies)
        # Interpretation is a separate, optional artifact phase. It cannot
        # change native finding identity, coverage, authority, or the scan key.
        review = None
        review_status = "not_requested"
        review_readable = False
        if request.review_ref:
            try:
                _, raw = await self.read(request.review_ref)
                review_readable = True
                review = SecurityReview.model_validate_json(raw)
                if not request.scope.equivalent(review.scope):
                    raise ValueError("review scope differs from admitted scope")
                # An interpretation of an export cites its sanitized file and
                # lines; it stays an interpretation, never an analyzer finding.
                exports = [
                    SimpleNamespace(
                        files=[
                            SimpleNamespace(
                                artifact_ref=row["artifactRef"],
                                file_name=row["fileName"],
                                line_count=row["lineCount"],
                                sanitized_ref=row["sanitizedRef"],
                            )
                            for row in item.get("files", [])
                        ]
                    )
                    for item in work.get("scannerSummaries", [])
                    if item.get("scanner") == "batfish"
                ]
                if review_locator_errors(review, exports):
                    raise ValueError(
                        "network interpretations must cite the sanitized export and lines"
                    )
                native_ids = {row["findingId"] for row in comparison["findings"]}
                if any(
                    item.native_finding_id and item.native_finding_id not in native_ids
                    for item in review.interpretations
                ):
                    raise ValueError(
                        "interpretation references an unknown native finding"
                    )
                total = 0
                for ref in review.evidence_refs():
                    _, body = await self.read(ref)
                    total += len(body)
                    if total > _MAX_INPUT_BYTES:
                        raise ValueError("review evidence exceeds the input bound")
                review_refs = review.evidence_refs()
                if (
                    review.candidate_ref.startswith("art_")
                    and review.candidate_ref not in review_refs
                ):
                    _, body = await self.read(review.candidate_ref)
                    total += len(body)
                    if total > _MAX_INPUT_BYTES:
                        raise ValueError("review evidence exceeds the input bound")
                    review_refs.append(review.candidate_ref)

                async def review_dependencies():
                    return [
                        ArtifactDependency(
                            ref, self.digests[ref], True, "security.review.evidence"
                        )
                        for ref in review_refs
                    ]

                await self.seal(request.review_ref, review_dependencies)
                _root, links, _pinned, _policy = await self.service.get_metadata(
                    artifact_id=request.review_ref, access=self.access
                )
                if not any(
                    link.link_type == "security.review"
                    and link.workflow_id == self.execution["workflow_id"]
                    and link.run_id == self.execution["run_id"]
                    for link in links
                ):
                    await self.service.link_artifact(
                        artifact_id=request.review_ref,
                        principal=self.principal,
                        execution_ref={**self.execution, "link_type": "security.review"},
                    )
                review_status = "completed"
            except Exception as exc:
                review = None
                review_status = "unavailable"
                diagnostics.append(
                    {"boundary": "agent-review", "error": type(exc).__name__}
                )
        controls = None
        if request.control_assessment is not None:
            try:
                controls = await self.prepare_controls(
                    request,
                    comparison,
                    scan_ref=scan_ref,
                    comparison_ref=comparison_ref,
                    now=now,
                    review=review,
                    review_status=review_status,
                    review_readable=review_readable,
                    framework_pack_context=framework_pack_context,
                )
            except Exception as exc:
                # Control/report failures cannot erase sealed native outcomes.
                diagnostics.append(
                    {
                        "boundary": "control-assessment",
                        "error": (
                            exc.message
                            if isinstance(exc, ToolFailure)
                            else type(exc).__name__
                        ),
                    }
                )
        outputs = {
            "scanOutcome": work["scanOutcome"],
            "originalOutcomes": work["originalOutcomes"],
            "scanRef": scan_ref,
            "comparisonRef": comparison_ref,
            "baselineRef": request.baseline_ref,
            "baselineStatus": comparison["baselineStatus"],
            "coverageStatus": comparison["coverageStatus"],
            "counts": comparison["counts"],
            "diagnostics": [*work["diagnostics"], *diagnostics],
            "budget": request.budget.model_dump(mode="json", by_alias=True),
            "publicationOutcome": "published",
            "reviewRef": request.review_ref,
            "reviewStatus": review_status,
            "scannerSummaries": work.get("scannerSummaries", []),
        }
        # Mapping relationships depend on today's control plan, unlike the
        # immutable native scan. Never reuse a previous plan's review results.
        outputs["scannerSummaries"] = [dict(row) for row in outputs["scannerSummaries"]]
        for scanner in outputs["scannerSummaries"]:
            if scanner.get("scanner") != "prowler":
                continue
            source = inputs.get(scanner["summaryRef"])
            if source is None:
                continue
            current_cloud = CloudAssessmentSummary.model_validate_json(source[1])
            scanner["mappingReviews"] = review_cloud_mappings(
                current_cloud, request.control_assessment
            )
        if comparison["productComparison"] is not None:
            outputs.update(
                productBaselineRef=request.product_baseline_ref,
                productComparisonStatus=comparison["productComparison"]["status"],
                productApprovalStatus=comparison["productComparison"]["approvalStatus"],
            )
        if request.control_assessment is not None:
            outputs["controlAssessmentStatus"] = (
                "completed" if controls else "unavailable"
            )
        if controls:
            control_ref, control_report = controls
            outputs.update(
                controlAssessmentRef=control_ref,
                # Pack narrative belongs in the retained report, not a potentially
                # multi-megabyte Temporal activity result.
                frameworkPack=(
                    _pack_output(
                        control_report.framework_pack,
                        ("id", "edition", "revision", "artifactRef", "sha256"),
                    )
                    if control_report.framework_pack
                    else None
                ),
                assessmentIntelligenceChanges=control_report.intelligence_changes,
                frameworkPackDiagnostics=control_report.diagnostics[:8],
                controlAssessmentCounts={
                    value: sum(
                        row.conclusion == value for row in control_report.requirements
                    )
                    for value in (
                        "satisfied",
                        "not_satisfied",
                        "inconclusive",
                        "not_assessed",
                    )
                },
            )
            if len(control_report.diagnostics) > 8:
                outputs["frameworkPackDiagnosticsOmitted"] = (
                    len(control_report.diagnostics) - 8
                )
            if control_report.framework_packs:
                outputs["frameworkPacks"] = [
                    _pack_output(
                        pack,
                        (
                            "id",
                            "edition",
                            "revision",
                            "artifactRef",
                            "sha256",
                            "conclusionCounts",
                            "coverageCounts",
                            "previousAssessmentStatus",
                        ),
                    )
                    for pack in control_report.framework_packs
                ]
        github = work.get("githubAlerts")
        if github is not None:
            outputs["githubAlerts"] = {
                "nativeRef": github["nativeRef"],
                "subjectRevision": github["subjectRevision"],
                "categories": {
                    category: {
                        key: row[key]
                        for key in (
                            "outcome",
                            "coverage",
                            "findings",
                            "otherRevision",
                            "closed",
                            "outOfScope",
                        )
                    }
                    for category, row in github["categories"].items()
                },
                "unverified": github["unverified"],
            }
        evidence = [scan_ref] + ([github["nativeRef"]] if github else [])
        if controls:
            evidence += [comparison_ref, control_ref]
        if identity:
            outputs["identityLifecycle"] = identity
            evidence += [identity["evidenceRef"], identity["reviewEvidenceRef"]]
        if change_control:
            outputs["githubChangeControl"] = change_control
            evidence += [
                change_control["evidenceRef"],
                change_control["reviewEvidenceRef"],
            ]
        summary_ref = None
        if plan_run is not None:
            evidence.append(plan_run["ref"])
            outputs["securityPlanRunRef"] = plan_run["ref"]
            outputs["planAgainstActual"] = plan_run["record"]["counts"]
            outputs["diagnostics"].extend(plan_run["diagnostics"])
        if security_plan is not None:
            from moonmind.security.security_plan import gap_list

            plan_ref, plan_identity, plan = security_plan
            evidence.append(plan_ref)
            outputs.update(
                securityPlanRef=plan_ref,
                securityPlanIdentity=plan_identity,
                securityPlanGaps=len(gap_list(plan)),
            )
        methodology = None
        if methodology_plan is not None:
            try:
                methodology = await self.prepare_methodology(
                    request, methodology_plan, work.get("scannerSummaries", [])
                )
                methodology_ref, methodology_report = methodology
                evidence.append(methodology_ref)
                outputs.update(
                    methodologyRef=methodology_ref,
                    methodologyStatus=(
                        "complete" if methodology_report["complete"] else "incomplete"
                    ),
                )
            except Exception as exc:
                outputs["methodologyStatus"] = "unavailable"
                outputs["diagnostics"].append(
                    {"boundary": "methodology", "error": type(exc).__name__}
                )
        report_scope = (
            "partial"
            if request.methodology is not None
            and outputs.get("methodologyStatus") != "complete"
            else comparison["coverageStatus"]
        )
        try:
            project_summary = ""
            project_digest = None
            if request.assessment_project is not None:
                project = request.assessment_project
                project_digest = project.digest
                project_ref = await self.project_snapshot_ref(project)
                evidence.append(project_ref)
                outputs["assessmentProjectRef"] = project_ref
                # Retained configuration is context, not a claim that every
                # candidate asset was examined or retention intent enforced.
                project_summary = (
                    f"\n## Assessment context\n\n{project.project_name} / {project.environment_name} "
                    f"(saved version {project.source_version}).\n\n"
                    f"Purpose: {project.purpose}\n\nBoundaries: {project.boundaries}\n\n"
                    f"Exact configuration: {project_ref}. These are reusable inputs, not execution authority. "
                    "Candidate targets and retention intent do not establish tested coverage, grants, or retention policy.\n"
                )
            from moonmind.security.assessment_reports import render_assessment_details

            details = render_assessment_details(
                comparison,
                request=request,
                comparison_ref=comparison_ref,
                review_status=review_status,
                work=work,
                coverage_status=report_scope,
                native_reports=[
                    (row["summaryRef"], inputs[row["summaryRef"]][1])
                    for row in work.get("scannerSummaries", [])
                    if row["summaryRef"] in inputs
                ],
            )
            if request.report_context:
                context_body = _json(
                    request.report_context.model_dump(mode="json", by_alias=True)
                )
                context_key = content_key([context_body.decode("utf-8")])
                saved_context = await self.saved(
                    kind="security.report-context", key=context_key
                )
                context_ref = (
                    saved_context[0]
                    if saved_context
                    else await self.write(
                        context_body,
                        kind="security.report-context",
                        key=context_key,
                    )
                )
                evidence.append(context_ref)
                outputs["reportContextRef"] = context_ref
                details += f"\nAttributed report context: {context_ref}.\n"
            summary = (
                _summary(comparison, coverage_status=report_scope)
                + details
                + project_summary
                + _scanner_summary(work.get("scannerSummaries", []))
                + _github_summary(github)
                + _review_summary(review, review_status)
            ).encode()
            if security_plan is not None:
                from moonmind.security.security_plan import render_security_plan

                summary += render_security_plan(plan, plan_ref=plan_ref).encode()
            if plan_run is not None:
                from moonmind.security.security_plan_run import (
                    render_plan_against_actual,
                )

                summary += render_plan_against_actual(
                    plan_run["record"], ref=plan_run["ref"]
                ).encode()
            if methodology:
                from moonmind.security.web_api_methodology import render_methodology

                summary += render_methodology(methodology_report).encode()
            elif request.methodology is not None:
                summary += b"\nWeb/API methodology coverage unavailable; native evidence retained. Objectives remain Unverified.\n"
            if identity:
                from moonmind.security.okta_evidence import render_identity_summary

                summary += render_identity_summary(identity).encode()
            if change_control:
                from moonmind.security.github_change_control import render_summary

                summary += render_summary(change_control).encode()
            if controls:
                from moonmind.security.control_assessments import (
                    render_control_assessment,
                )

                controls_text = render_control_assessment(
                    control_report, structured_ref=control_ref
                ).encode()
                if framework_pack_context:
                    title, _, rest = summary.partition(b"\n")
                    summary = title + b"\n" + controls_text + rest
                else:
                    summary += controls_text
            elif request.control_assessment is not None:
                summary += b"\nRequirement assessment is unavailable. Native results are retained; requirement conclusions remain Unverified.\n"
            from moonmind.security.assessment_reports import bound_report_presentation

            structured_refs = [comparison_ref, *evidence]
            if review_readable:
                structured_refs.append(request.review_ref)
            summary = bound_report_presentation(
                summary, structured_refs=structured_refs
            )
            summary_key = content_key(
                [
                    report_key,
                    "summary",
                    "professional-report/v4",
                    (
                        request.report_context.model_dump(mode="json", by_alias=True)
                        if request.report_context
                        else None
                    ),
                    EVIDENCE_TRANSFORMATION_VERSION,
                    request.review_ref,
                    review_status,
                ]
                + (
                    [
                        outputs.get("methodologyStatus"),
                        methodology_ref if methodology else None,
                        # Refresh changed presentations without repeating native work.
                        hashlib.sha256(summary).hexdigest(),
                    ]
                    if request.methodology is not None
                    else []
                )
                + ([project_digest] if project_digest else [])
                + ([security_plan[1]] if security_plan else [])
                + ([plan_run["ref"]] if plan_run else [])
                + (
                    [control_ref]
                    if controls
                    else [outputs.get("controlAssessmentStatus")]
                )
            )
            saved_summary = await self.service.list_for_execution(
                **self.execution, link_type="report.primary", access=self.access
            )
            summary_ref = next(
                (
                    item.artifact_id
                    for item in saved_summary
                    if (item.metadata_json or {}).get("subject") == summary_key
                    and getattr(item.status, "value", item.status) == "complete"
                ),
                None,
            )
            if summary_ref is None:
                summary_ref = await self.write(
                    summary,
                    kind="report.primary",
                    key=summary_key,
                    content_type="text/markdown",
                )
            else:
                # As with native saved work, incomplete upload intents are not
                # reusable; completed reports still require current read access.
                await self.read(summary_ref)

            async def summary_dependencies():
                # Interpretation is optional: it never holds native retention.
                optional = [request.review_ref] if review_readable else []
                if review is not None:
                    optional += review.evidence_refs()
                return [
                    ArtifactDependency(
                        comparison_ref,
                        await self.digest(comparison_ref),
                        True,
                        "security.comparison",
                    ),
                    *[
                        ArtifactDependency(
                            ref, await self.digest(ref), True, "security.evidence"
                        )
                        for ref in evidence
                    ],
                    *(
                        ArtifactDependency(
                            ref, self.digests[ref], False, "security.review"
                        )
                        for ref in optional
                    ),
                ]

            await self.seal(summary_ref, summary_dependencies)
            for ref, link_type in (
                (comparison_ref, "report.structured"),
                *((ref, "report.evidence") for ref in evidence),
            ):
                await self.service.link_artifact(
                    artifact_id=ref,
                    principal=self.principal,
                    execution_ref={**self.execution, "link_type": link_type},
                )
            if controls:
                await self.service.link_artifact(
                    artifact_id=control_ref,
                    principal=self.principal,
                    execution_ref={**self.execution, "link_type": "report.structured"},
                )
            if methodology:
                await self.service.link_artifact(
                    artifact_id=methodology_ref,
                    principal=self.principal,
                    execution_ref={**self.execution, "link_type": "report.structured"},
                )
            if review_readable:
                await self.service.link_artifact(
                    artifact_id=request.review_ref,
                    principal=self.principal,
                    execution_ref={**self.execution, "link_type": "report.evidence"},
                )
            outputs["reportBundle"] = build_report_bundle_result(
                primary_report_ref={"artifact_id": summary_ref},
                structured_ref={
                    "artifact_id": (control_ref if controls else comparison_ref)
                },
                evidence_refs=[{"artifact_id": ref} for ref in evidence]
                + ([{"artifact_id": request.review_ref}] if review_readable else []),
                report_type="security_assessment",
                report_scope=report_scope,
                sensitivity="restricted",
                counts=comparison["counts"],
            )
        except Exception as exc:
            # The durable scanner result and comparison remain readable even
            # when dashboard publication fails. Retrying reuses those results.
            outputs["publicationOutcome"] = "failed"
            outputs["diagnostics"].append(
                {"boundary": "report-publication", "error": type(exc).__name__}
            )
        if request.oscal_export is not None:
            from moonmind.workflows.skills.security_oscal import export_assessment

            outputs["oscalExport"] = await export_assessment(
                self,
                request=request,
                comparison=comparison,
                comparison_ref=comparison_ref,
                controls=controls,
            )
        if request.evidence_export is not None and len(request.selected_packs) > 1:
            outputs["evidenceExport"] = {
                "status": "unsupported",
                "diagnostics": [
                    {
                        "code": "multiple_framework_packs",
                        "message": "Evidence export supports one framework pack per assessment. This assessment selected multiple packs.",
                    }
                ],
            }
        elif request.evidence_export is not None:
            from moonmind.workflows.skills.security_evidence_export import (
                associated_evidence,
                export_selected_evidence,
            )

            outputs["evidenceExport"] = await export_selected_evidence(
                self,
                selection=request.evidence_export,
                associated=associated_evidence(
                    request=request,
                    work=work,
                    outputs=outputs,
                    evidence=evidence,
                    summary_ref=summary_ref,
                    review=review,
                ),
            )
        return ToolResult(status="COMPLETED", outputs=outputs)


def _json(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def _native_refs(work: Mapping[str, Any]) -> list[str]:
    """Readable native and product evidence cited by a saved scan."""
    refs = [
        ref
        for summary in work.get("scannerSummaries", [])
        for ref in summary["nativeRefs"].values()
    ]
    if work.get("githubAlerts") is not None:
        refs.append(work["githubAlerts"]["nativeRef"])
    return list(dict.fromkeys([*refs, *work.get("productEvidenceRefs", [])]))


def _scan_citations(work: Mapping[str, Any]) -> set[str]:
    deployment = work["observation"].get("deployment")
    return {
        ref
        for finding in work["observation"]["findings"]
        for ref in finding["evidenceRefs"]
    } | {
        ref
        for component in (deployment["components"] if deployment else [])
        for ref in _artifact_refs(component["evidenceRefs"])
    }


def _artifact_refs(refs) -> list[str]:
    """Evidence that names an artifact; other references stay text."""
    return [ref for ref in refs if ARTIFACT_ID_PATTERN.fullmatch(ref)]


def _decision_citations(comparison: Mapping[str, Any]) -> set[str]:
    return set(
        _artifact_refs(
            ref
            for row in comparison["decisions"]
            for ref in row["decision"]["evidenceRefs"]
        )
    )


def _comparison_citations(comparison: Mapping[str, Any]) -> set[str]:
    return (
        {
            ref
            for row in comparison["findings"]
            for ref in row["finding"]["evidenceRefs"]
        }
        | _decision_citations(comparison)
        | _product_citations(comparison)
    )


def _product_citations(comparison: Mapping[str, Any]) -> set[str]:
    product = comparison.get("productComparison")
    return set(_artifact_refs(product.get("evidenceRefs", []))) if product else set()


def _history_evidence(
    cited: set[str], history: Mapping[str, str]
) -> list[ArtifactDependency]:
    """Cited earlier evidence, with the digest its baseline's seal verified.

    Other citations are not guessed into artifacts: a retained report is
    sealed as an input, while its own references remain its producer's.
    """
    return [
        ArtifactDependency(ref, history[ref], True, "security.evidence")
        for ref in sorted(cited & history.keys())
    ]


async def seal_retained_assessment_root(
    service: Any, *, artifact: Any, payload: bytes, access: ArtifactAccessContext
) -> None:
    """Seal a scan or comparison root its producer published without a seal.

    Only exact identities are certified: a scan's inputs must reproduce its
    recorded work identity, and a comparison requires its sealed scan, the
    seal of any baseline it compared against and its decisions' evidence. Any
    other root stays unsealed; completed scanners are never replayed.
    """
    document = json.loads(payload)
    if document.get("schemaVersion") != "security-comparison/v1":
        entries = await _retained_scan_dependencies(service, document, access)
    else:
        comparison = Comparison.model_validate(document)
        if not comparison.scan_ref:
            raise TemporalArtifactStateError("Retained comparison has no scan")
        scan, scan_payload = await service.read(
            artifact_id=comparison.scan_ref, access=access
        )
        if await _proof(service, comparison.scan_ref, access) is None:
            await _record(
                service,
                scan.artifact_id,
                await _retained_scan_dependencies(
                    service, json.loads(scan_payload), access
                ),
                access,
            )
        entries = [
            ArtifactDependency(scan.artifact_id, scan.sha256, True, "security.scan")
        ]
        history: dict[str, str] = {}
        if comparison.baseline_status == "available" and comparison.baseline_ref:
            proof = await _proof(service, comparison.baseline_ref, access)
            if proof is None:
                # Its cited history is unverified; an immutable seal without
                # it would certify an incomplete closure.
                raise TemporalArtifactStateError(
                    "Retained comparison baseline is unsealed"
                )
            history = {
                entry.artifact_id: entry.sha256 for entry in proof if entry.required
            }
            history[comparison.baseline_ref] = await _current_digest(
                service, comparison.baseline_ref, access
            )
            entries.append(
                ArtifactDependency(
                    comparison.baseline_ref,
                    history[comparison.baseline_ref],
                    True,
                    BASELINE_ROLE,
                )
            )
        entries += _history_evidence(_comparison_citations(document), history)
        # Decision evidence no baseline verified was admitted by this
        # comparison, so it is required exactly as its producer now seals it.
        entries += [
            ArtifactDependency(
                ref,
                await _current_digest(service, ref, access),
                True,
                "security.evidence",
            )
            for ref in sorted(_decision_citations(document) - history.keys())
        ]
        entries += [
            ArtifactDependency(
                ref,
                await _current_digest(service, ref, access),
                True,
                "security.product-evidence",
            )
            for ref in sorted(_product_citations(document) - history.keys())
        ]
        # History the baseline's seal verified may belong to an earlier
        # occurrence's workflow; only this seal verifies it through that proof.
        access = access._with_verified_inputs(history)
    await _record(service, artifact.artifact_id, entries, access)


async def _retained_scan_dependencies(service, work, access):
    observation = Observation.model_validate(work["observation"])
    if "retained_completed_work" in work["originalOutcomes"]:
        # Its evidence came from a baseline this root does not record.
        raise TemporalArtifactStateError("Retained scan baseline is unknown")
    inputs = [
        value
        for _, value in sorted(
            (int(key[5:]), value)
            for key, value in observation.provenance.items()
            if re.fullmatch(r"input\d+", key)
        )
    ]
    digests = {ref: await _current_digest(service, ref, access) for ref in inputs}
    scope = observation.scope.model_dump(mode="json")
    if observation.provenance.get("assessmentWork") not in {
        content_key({"scope": scope, "tools": list(tools), "inputs": digests})
        for tools in _RECORDED_TOOLS
    }:
        raise TemporalArtifactStateError(
            "Retained scan inputs do not reproduce its work identity"
        )
    return [
        *(
            ArtifactDependency(ref, digests[ref], True, "security.input")
            for ref in inputs
        ),
        *[
            ArtifactDependency(
                ref,
                await _current_digest(service, ref, access),
                True,
                "security.native",
            )
            for ref in _native_refs(work)
        ],
    ]


async def _current_digest(service, ref, access) -> str:
    # Completed artifacts are immutable; the owner still verifies stored bytes.
    item, *_ = await service.get_metadata(artifact_id=ref, access=access)
    return item.sha256


async def _proof(service, ref, access):
    return await service.dependency_proof(root_artifact_id=ref, access=access)


async def _record(service, root, entries, access) -> None:
    await service.record_verified_dependencies(
        root_artifact_id=root,
        dependencies=entries,
        access=access,
        bytes_only_roles={BASELINE_ROLE, CITED_PLAN_ROLE},
    )


def _summary(comparison: dict, *, coverage_status: str | None = None) -> str:
    counts = comparison["counts"]
    return "\n".join(
        [
            "# Security assessment",
            "",
            f"Coverage: {coverage_status or comparison['coverageStatus']}. Baseline: {comparison['baselineStatus']}.",
            *(
                [f"Native comparison coverage: {comparison['coverageStatus']}."]
                if coverage_status and coverage_status != comparison["coverageStatus"]
                else []
            ),
            *[f"- {key.replace('_', ' ')}: {value}" for key, value in counts.items()],
            "",
            "Absence describes comparable completed coverage only; it is not a confirmed fix.",
            (
                "Remediated verified requires comparable absence and a linked "
                "passing fix_retest. Upstream fixed, dismissed or resolved "
                "states remain attributable closure claims until then."
            ),
            *(
                [
                    "Refreshed intelligence may explain new or absent findings: "
                    + ", ".join(comparison["intelligenceChanges"])
                    + "."
                ]
                if comparison.get("intelligenceChanges")
                else []
            ),
            *[
                f"- decision on {row['decision']['findingId'][:12]} requires review: "
                + ", ".join(row["reviewReasons"]).replace("_", " ")
                for row in comparison["decisions"]
                if row["status"] == "review_required"
            ],
            "Stale or partial evidence and expired decisions require review.",
            "Finding evidence, provenance and attributed decisions are retained in the structured report.",
            "",
        ]
    ) + _product_summary(comparison.get("productComparison"))


def _product_summary(product: dict | None) -> str:
    if product is None:
        return ""

    def text(value):
        return html.escape(redact_sensitive_text(str(value)), quote=True)

    baseline = product["baseline"]
    deployment = product["deployment"]
    lines = [
        "",
        "## Assessed product baseline comparison",
        "",
        f"Product baseline: {text(product['baselineRef'])}. Comparison: {product['status']}.",
        f"Approval evidence: {product['approvalStatus']}. Independent assurance: Unverified.",
        f"Baseline identity: {text(baseline['baselineId'] if baseline else 'unavailable')}; state: {text(baseline['state'] if baseline else 'unavailable')}.",
        f"Observed deployment: {text(deployment['deploymentId'] if deployment else 'unavailable')}.",
        text(product["interpretation"]),
    ]
    for row in product["components"]:
        lines.append(
            f"- {text(row['kind'])} / {text(row['id'])}: {row['status']}. {text(row['reason'])}"
        )
        for name in ("expected", "observed"):
            component = row[name]
            if component:
                lines.append(
                    f"  {name}: {text(component['identity'])}; method: {text(component['method'])}; "
                    f"evidence: {text(', '.join(component['evidenceRefs']))}; "
                    f"omission: {text(component['omissionReason'] or 'none')}."
                )
        if row["approvedChangeId"]:
            lines.append(
                f"  Recorded approved change: {text(row['approvedChangeId'])}."
            )
    if baseline:
        for record in [
            *baseline["records"],
            *[change["record"] for change in baseline["approvedChanges"]],
        ]:
            lines.append(
                f"- {record['stage']} record for {text(record['product'])} / {text(record['baselineId'])}: "
                f"{record['status']}; {text(record['reason'])}; verifier: {text(record['verifier'])}; "
                f"evidence: {text(', '.join(record['evidenceRefs']))}."
            )
    lines += [f"- Reason: {text(reason)}" for reason in product["reasons"]]
    lines += [f"- Scope omission: {text(reason)}" for reason in product["omissions"]]
    external = product["externalVerification"]
    lines.append(
        f"Unverified: {text(external['reason'])} Verifiable by: {text(external['verifiableBy'])}"
    )
    return "\n".join(lines) + "\n"


def _scanner_summary(summaries: list[dict]) -> str:
    lines = []
    for summary in summaries:
        lines += [
            "",
            f"Scanner: {summary['scanner']}"
            + (f" on {summary['target']}" if summary.get("target") else "")
            + f". Coverage: {summary['coverage']}."
            + (f" Outcome: {summary['outcome']}." if summary.get("outcome") else ""),
            f"Execution: {json.dumps(summary['execution'], sort_keys=True)}.",
            "Verification: not performed.",
            "Native evidence: " + ", ".join(summary["nativeRefs"].values()) + ".",
        ]
        if summary["limitations"]:
            lines.append("Limitations: " + ", ".join(summary["limitations"]) + ".")
        if summary.get("interpretation"):
            lines.append(summary["interpretation"])
        if summary["scanner"] == "dns":
            lines.append(
                "DNS checks: " + json.dumps(summary["checks"], sort_keys=True) + "."
            )
            lines.append(
                "Covered questions: "
                + json.dumps(summary["coveredQuestions"], sort_keys=True)
                + "."
            )
            lines.append(
                "Uncovered questions: "
                + json.dumps(summary["uncoveredQuestions"], sort_keys=True)
                + "."
            )
            lines.append("Coverage expires: " + str(summary["coverageExpiresAt"]) + ".")
        if summary["scanner"] == "openscap":
            lines += _endpoint_summary_lines(summary)
        if summary["scanner"] == "batfish":
            lines += _network_summary_lines(summary)
        if summary["scanner"] == "service-inventory":
            lines.append(summary["attribution"])
            lines.append(
                "Reduced coverage: "
                + ("yes" if summary["reducedCoverage"] else "no")
                + "."
            )
            if summary["missingEndpoints"]:
                lines.append(
                    "Untested endpoints: "
                    + ", ".join(summary["missingEndpoints"])
                    + "."
                )
        if summary["scanner"] == "application-access":

            def safe(value):
                value = html.escape(redact_sensitive_text(str(value)), quote=True)
                return re.sub(r"([\\`*_[\]{}()#!|>])", r"\\\1", value)

            for row in summary["cases"]:
                request = row["request"]
                transport = (
                    f"{safe(request['protocol'])} {safe(request['messageType'])} "
                    f"({safe(request['effect'])}; operation {safe(request['realtimeCaseRef'])}), "
                    if request.get("realtimeCaseRef") is not None
                    else ""
                )
                lines.append(
                    f"- Case {safe(row['caseRef'])}: {safe(row['identityRef'])} on {safe(row['resourceRef'])}, "
                    f"{transport}{safe(request['method'])} {safe(request['path'])}. "
                    f"Expected {row['expected']}; observed {row['observed']}. "
                    f"Authentication {row['authenticationState']}; outcome {row['outcome']}; coverage {row['coverage']}. "
                    f"Reasons: {', '.join(row['reasons']) or 'none'}."
                )
        if summary["scanner"] == "rng":
            for key, label in (
                ("implementationReview", "Implementation observations"),
                ("statisticalFindings", "Statistical findings"),
                ("externalClaims", "Externally reported claims (Unverified)"),
            ):
                lines.append(f"{label}: {json.dumps(summary[key], sort_keys=True)}")
    return "\n".join(lines) + ("\n" if lines else "")


def _endpoint_entry(summary: EndpointAssessmentSummary, ref: str, observation):
    """The retained-report record of one endpoint result, with per-rule evidence."""
    content, subject = summary.content, summary.subject
    return {
        "scanner": "openscap",
        "target": f"{summary.admission.asset} ({subject.identity})",
        "summaryRef": ref,
        "nativeRefs": {"results": summary.native_ref},
        "coverage": (
            "complete"
            if all(row.status == "complete" for row in observation.coverage)
            else "partial"
        ),
        "execution": {"results": summary.counts, "platform": summary.platform},
        "limitations": list(summary.limitations),
        "verification": "recomputed_from_retained_results",
        "interpretation": summary.interpretation,
        "observation": subject.statement,
        "content": {
            "benchmark": content.benchmark_id,
            "benchmarkVersion": content.benchmark_version,
            "profile": content.profile_id,
            "family": content.family,
            "alignedWith": content.aligned_with,
            "contentDigest": content.content_digest,
            "contentRelease": content.content_release,
            "tailoring": content.tailoring.model_dump(mode="json", by_alias=True),
        },
        "contentRights": summary.content_rights,
        "unsupportedPlatforms": list(summary.unsupported_platforms),
        "rules": [
            rule.model_dump(mode="json", by_alias=True, exclude_none=True)
            for rule in summary.rules
            if rule.result != "notselected"
        ],
    }


def _endpoint_summary_lines(summary: dict) -> list[str]:
    content = summary["content"]
    lines = [
        summary["observation"],
        "Content: "
        + " ".join(
            str(value)
            for value in (
                content["benchmark"],
                content["benchmarkVersion"],
                content["profile"],
            )
            if value
        )
        + f" ({content['family']}"
        + (f", aligned with {content['alignedWith']}" if content["alignedWith"] else "")
        + f"; tailoring {content['tailoring']['state']}).",
        summary["contentRights"],
        "Unsupported coverage: " + ", ".join(summary["unsupportedPlatforms"]) + ".",
        "Per-rule evidence:",
    ]
    rules = summary["rules"]
    for rule in rules[:500]:
        lines.append(
            # Rule IDs are checked tokens without backticks; code spans keep
            # their underscores literal.
            f"- `{rule['ruleId']}`: {rule['result']} ({rule['state']})"
            + (f". {rule['reason']}" if rule.get("reason") else ".")
        )
    if len(rules) > 500:
        lines.append(
            f"- {len(rules) - 500} more rules are listed in the retained summary."
        )
    return lines


def _network_summary_lines(summary: dict) -> list[str]:
    def safe(value):
        value = html.escape(redact_sensitive_text(str(value)), quote=True)
        return re.sub(r"([\\`*_[\]{}()#!|>])", r"\\\1", value)

    lines = [
        f"Exported configuration evidence (sensitivity {safe(summary['sensitivity'])}). "
        + safe(summary["provenance"])
    ]
    for row in summary["files"]:
        identity = " ".join(
            safe(row[key]) for key in ("vendor", "os", "version") if row.get(key)
        )
        lines.append(
            f"- Export {safe(row['fileName'])} ({safe(row['artifactRef'])}): device "
            f"{safe(row['device'])}, exported {safe(row['exportedAt'])} by "
            f"{safe(row['supplier'])}, fresh until {safe(row['expiresAt'])}; "
            f"{safe(identity or 'vendor and version not identified')}; "
            f"parse {safe(row.get('parseStatus') or 'not analyzed')}; coverage "
            f"{safe(row['coverage'])}; {row['redactedLines']} lines with secrets "
            "redacted."
        )
    for gap in summary["gaps"]:
        lines.append(
            f"- Coverage gap {safe(gap['code'])}"
            + (f" in {safe(gap['file'])}" if gap.get("file") else "")
            + (
                f" lines {', '.join(str(line) for line in gap['lines'])}"
                if gap.get("lines")
                else ""
            )
            + f": {safe(gap['detail'])}"
        )
    for row in summary.get("comparisons", []):
        label = {
            "contradiction": "Contradiction",
            "corroboration": "Corroboration",
        }.get(row["relation"], "Not comparable")
        lines.append(
            f"- {label} with the service inventory at {safe(row['endpoint'])}: "
            f"{safe(row['detail'])}"
            + (
                " The affected requirements are inconclusive."
                if row["relation"] == "contradiction"
                else ""
            )
        )
    lines.append(safe(summary["qualification"]))
    return lines


def _github_summary(github: dict | None) -> str:
    if github is None:
        return ""
    lines = [
        "",
        f"GitHub alerts: {github['repository']} {github['ref'] or 'unresolved ref'} at "
        f"{github['subjectRevision'] or 'an unavailable revision'}.",
        "Imported upstream observations; MoonMind did not run these scanners.",
    ]
    for category, row in github["categories"].items():
        lines.append(
            f"- {category}: {row['outcome']}, coverage {row['coverage']}, "
            f"{row['findings']} findings, {row['otherRevision']} only at another "
            f"revision, {row['closed']} closed, {row['outOfScope']} outside scope."
        )
    lines += [
        f"- Unverified {row['category']} ({row['outcome']}): {row['nextStep']}"
        for row in github["unverified"]
    ]
    return "\n".join(lines) + "\n"


def _review_summary(review: SecurityReview | None, status: str) -> str:
    if status == "not_requested":
        return ""
    if review is None:
        return "\nAgent interpretation unavailable. Native findings and coverage are retained.\n"

    def text(value: str) -> str:
        value = html.escape(
            redact_sensitive_text(value).replace("\n", " ").replace("\r", " ")
        )
        return re.sub(r"([\\`*_[\]{}()#!|>])", r"\\\1", value)

    lines = [
        "",
        "## Agent interpretation",
        "",
        f"Examined candidate: {text(review.candidate_ref)}.",
        "These are agent interpretations, not scanner facts, test outcomes or confinement attestations.",
        "",
        "### Threat model",
        "",
        *[f"- Entry point: {text(item)}" for item in review.threat_model.entry_points],
        *[
            f"- Trust boundary: {text(item)}"
            for item in review.threat_model.trust_boundaries
        ],
        *[f"- Invariant: {text(item)}" for item in review.threat_model.invariants],
    ]
    for item in review.interpretations:
        subject = item.subject
        lines += [
            "",
            f"- {text(item.id)}: {item.disposition} ({item.evidence_status}). {text(item.hypothesis)}",
            f"  Examined {text(subject.asset)} at {text(subject.locator)}; identity {text(subject.identity)}; resource {text(subject.resource)}.",
            "  Evidence: " + ", ".join(text(ref) for ref in item.evidence_refs),
            *[f"  Limit: {text(limit)}" for limit in item.limitations],
        ]
    for retest in review.retests:
        lines += [
            "",
            f"- Retest {text(retest.hypothesis_id)}: agent-described coverage {retest.coverage}.",
            "  Changed: " + ", ".join(text(asset) for asset in retest.changed_assets),
            "  Covered: " + ", ".join(text(asset) for asset in retest.covered_assets),
            "  Original evidence: "
            + ", ".join(text(ref) for ref in retest.original_evidence_refs),
            "  Current evidence: "
            + ", ".join(text(ref) for ref in retest.current_evidence_refs),
            *[f"  Limit: {text(limit)}" for limit in retest.limitations],
        ]
    lines += ["", *[f"- Limit: {text(limit)}" for limit in review.limitations], ""]
    return "\n".join(lines)


async def security_assessment_handler(
    inputs: Mapping[str, Any], context: Mapping[str, Any] | None = None
) -> ToolResult:
    context = dict(context or {})
    try:
        request = AssessmentRequest.model_validate(inputs)
    except ValidationError as exc:
        from moonmind.security.evidence_exports import validation_summary

        raise ToolFailure(
            "INVALID_INPUT",
            "Invalid security assessment admission. "
            + validation_summary(exc, AssessmentRequest),
            False,
        ) from None
    required = ("namespace", "workflow_id", "run_id", "node_id")
    if any(not context.get(key) for key in required) or not context.get(
        "temporal_artifact_service"
    ):
        raise ToolFailure(
            "INVALID_INPUT",
            "Security assessment requires its execution and artifact context.",
            False,
        )
    principal = context.get("deployment_evidence_principal")
    if not principal:
        raise ToolFailure(
            "POLICY_VIOLATION", "Security assessment principal is unavailable.", False
        )
    effective_budget = (
        request.budget.as_flat() if request.budget.mode == "flat" else request.budget
    )
    remaining = effective_budget.max_seconds
    access = ArtifactAccessContext.for_activity(principal="system:security-assessment")
    from api_service.services.assessment_authorizations import AssessmentAuthorizationDenied

    try:
        occurrence = await context["temporal_artifact_service"].assessment_occurrence(access=access)
    except AssessmentAuthorizationDenied as exc:
        raise ToolFailure("POLICY_VIOLATION", str(exc), False) from None
    if activity.in_activity():
        remaining -= (
            datetime.now(UTC) - activity.info().scheduled_time
        ).total_seconds()
    if occurrence:
        remaining = min(remaining, (datetime.fromisoformat(occurrence["expiresAt"]) - datetime.now(UTC)).total_seconds())
    if remaining <= 0:
        raise ToolFailure("TIMEOUT", "Original assessment budget is exhausted.", False)
    async with asyncio.timeout(remaining):
        result = await AssessmentExecution(
            context["temporal_artifact_service"],
            principal=principal,
            context=context,
            access=access,
        ).execute(request)
        if occurrence:
            await context["temporal_artifact_service"].record_assessment_occurrence_evidence(
                access=access, comparison_ref=result.outputs["comparisonRef"],
            )
        return result


def register_security_assessment_tool_handler(dispatcher: Any) -> None:
    dispatcher.register_skill(skill_name=TOOL_NAME, handler=security_assessment_handler)
