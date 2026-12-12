from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .canonical import ContractError, canonical_bytes, load_json_strict, sha256_bytes, write_immutable


def _run(command: list[str], *, cwd: Path, environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=None if environment is None else {**os.environ, **environment},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        stdout = completed.stdout.decode("utf-8", errors="replace").strip()
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        raise ContractError(
            f"verification command failed ({' '.join(command)}): stdout={stdout!r} stderr={stderr!r}"
        )
    return completed


def verify_with_go(
    *,
    project_root: Path,
    ascendany_repo: Path,
    snapshot_path: Path,
    run_dir: Path,
) -> dict[str, Any]:
    run_dir = run_dir.resolve()
    model_path = run_dir / "ascendany.recommendation.inference-model.v1.json"
    catalog_path = run_dir / "ascendany.knowledge-catalog.recommendation.v1.json"
    trainer_report_path = run_dir / "trainer-report.v1.json"
    trainer_report_raw = trainer_report_path.read_bytes()
    trainer_report = load_json_strict(trainer_report_path)
    if trainer_report.get("schema") != "ascendany.recommendation.trainer-report.v1":
        raise ContractError("trainer report schema is invalid")
    expected_model_sha256 = trainer_report["model"]["sha256"]
    expected_catalog_sha256 = trainer_report["knowledgeCatalog"]["sha256"]
    if sha256_bytes(model_path.read_bytes()) != expected_model_sha256:
        raise ContractError("model bytes changed after trainer verification")
    if sha256_bytes(catalog_path.read_bytes()) != expected_catalog_sha256:
        raise ContractError("catalog bytes changed after trainer verification")

    backend = ascendany_repo.resolve() / "backend"
    snapshot_command = ["go", "run", "./cmd/ascendany-pintia-validate", str(snapshot_path.resolve())]
    snapshot_result = _run(snapshot_command, cwd=backend)
    model_command = [
        "go",
        "run",
        "./cmd/ascendany-model",
        "verify",
        "--model",
        str(model_path),
        "--sha256",
        expected_model_sha256,
        "--expected-purpose",
        "production",
    ]
    model_result = _run(model_command, cwd=backend)
    try:
        model_output = json.loads(model_result.stdout)
    except json.JSONDecodeError as error:
        raise ContractError("AscendAny model verifier returned invalid JSON") from error

    virtual_test = backend / "internal" / "recommendation" / "external_trainer_catalog_coverage_test.go"
    external_test = project_root.resolve() / "verification" / "catalog_coverage_test.go"
    with tempfile.TemporaryDirectory(prefix="ascendany-trainer-go-overlay-") as temporary:
        overlay_path = Path(temporary) / "overlay.json"
        overlay_path.write_text(
            json.dumps({"Replace": {str(virtual_test): str(external_test)}}, separators=(",", ":")),
            encoding="utf-8",
        )
        coverage_command = [
            "go",
            "test",
            f"-overlay={overlay_path}",
            "./internal/recommendation",
            "-run",
            "^TestExternalTrainerCatalogCoverage$",
            "-count=1",
            "-v",
        ]
        coverage_result = _run(
            coverage_command,
            cwd=backend,
            environment={
                "ASCENDANY_TRAINER_SNAPSHOT": str(snapshot_path.resolve()),
                "ASCENDANY_TRAINER_CATALOG": str(catalog_path),
                "ASCENDANY_TRAINER_CATALOG_SHA256": expected_catalog_sha256,
            },
        )
    coverage_log = coverage_result.stdout.decode("utf-8", errors="strict")
    if "exact current problem-fact coverage: 15 assignments" not in coverage_log:
        raise ContractError("Go coverage test did not attest exact 15-assignment coverage")
    snapshot_log = snapshot_result.stderr.decode("utf-8", errors="strict").strip()
    try:
        snapshot_output = json.loads(snapshot_log)
    except json.JSONDecodeError as error:
        raise ContractError("AscendAny snapshot validator returned invalid JSON") from error
    if snapshot_output.get("msg") != "snapshot accepted":
        raise ContractError("AscendAny snapshot validator did not attest acceptance")
    document = {
        "schema": "ascendany.recommendation.go-verification.v1",
        "modelVerifier": model_output,
        "snapshotValidator": {
            "accepted": True,
            "snapshotSha256": sha256_bytes(snapshot_path.read_bytes()),
            "schema": snapshot_output.get("schema"),
            "schemaSha256": snapshot_output.get("schemaSHA256"),
        },
        "catalogCoverage": {
            "passed": True,
            "exactCurrentProblemAssignments": 15,
            "catalogSha256": expected_catalog_sha256,
            "method": "Go test overlay calling recommendation.buildProblemFact and parseKnowledgeCatalog",
        },
        "commands": {
            "snapshot": " ".join(snapshot_command),
            "model": " ".join(model_command),
            "coverage": "go test -overlay=<temporary> ./internal/recommendation -run ^TestExternalTrainerCatalogCoverage$ -count=1 -v",
        },
    }
    raw = canonical_bytes(document)
    output_path = run_dir / "go-verification.v1.json"
    write_immutable(output_path, raw)
    final_verification = {
        **trainer_report,
        "schema": "ascendany.recommendation.trainer-verification.v1",
        "trainerReport": {
            "path": trainer_report_path.name,
            "sha256": sha256_bytes(trainer_report_raw),
        },
        "goVerification": {
            "path": output_path.name,
            "sha256": sha256_bytes(raw),
        },
        "contractChecks": {
            **trainer_report["contractChecks"],
            "authoritativeGoVerifier": "passed",
            "authoritativeSnapshotValidator": "passed",
            "exactCurrentProblemAssignments": 15,
        },
    }
    final_verification_raw = canonical_bytes(final_verification)
    final_verification_path = run_dir / "trainer-verification.v1.json"
    write_immutable(final_verification_path, final_verification_raw)
    verified_checksums = "".join(
        f"{sha256_bytes(path.read_bytes())}  {path.name}\n"
        for path in sorted(
            [
                model_path,
                catalog_path,
                run_dir / "ascendany.recommendation.training-input-provenance.v1.json",
                trainer_report_path,
                output_path,
                final_verification_path,
            ],
            key=lambda value: value.name,
        )
    ).encode("ascii")
    checksums_path = run_dir / "GO-VERIFIED-SHA256SUMS"
    write_immutable(checksums_path, verified_checksums)
    return {
        "path": str(output_path),
        "sha256": sha256_bytes(raw),
        "checksumsPath": str(checksums_path),
        "finalVerificationPath": str(final_verification_path),
        "finalVerificationSha256": sha256_bytes(final_verification_raw),
        "document": document,
    }
