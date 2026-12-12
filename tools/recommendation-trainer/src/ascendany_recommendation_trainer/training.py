from __future__ import annotations

import math
import os
import re
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import numpy as np
from scipy.optimize import minimize

from .canonical import (
    ContractError,
    canonical_bytes,
    load_json_strict,
    sha256_bytes,
    write_immutable,
)
from .catalog import validate_catalog
from .dataset import ACTOR_FEATURE_IDS, PROBLEM_FEATURE_IDS


MODEL_SCHEMA = "ascendany.recommendation.inference-model.v1"
PROVENANCE_SCHEMA = "ascendany.recommendation.training-input-provenance.v1"
TRAINER_REPORT_SCHEMA = "ascendany.recommendation.trainer-report.v1"
ALGORITHM = "knowledge_mirt_feature_v1"
INFERENCE_CONTRACT = "ascendany.recommendation.inference.v1"
TIMESTAMP_PATTERN = re.compile(
    r"^(?:000[1-9]|00[1-9][0-9]|0[1-9][0-9]{2}|[1-9][0-9]{3})-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{0,5}[1-9])?Z$"
)


@dataclass(frozen=True)
class FitResult:
    actor_weights: np.ndarray
    knowledge_biases: np.ndarray
    problem_weights: np.ndarray
    objective: float
    iterations: int
    converged: bool


def _feature_vector(items: Any, expected_ids: list[str], label: str) -> list[float]:
    if not isinstance(items, list) or len(items) != len(expected_ids):
        raise ContractError(f"{label} feature count is invalid")
    values: list[float] = []
    for expected_id, item in zip(expected_ids, items, strict=True):
        if not isinstance(item, dict) or set(item) != {"featureId", "value"} or item["featureId"] != expected_id:
            raise ContractError(f"{label} feature order differs from the contract")
        value = float(item["value"])
        if not math.isfinite(value):
            raise ContractError(f"{label} feature is non-finite")
        values.append(value)
    return values


def _normalization(rows: list[list[float]]) -> tuple[np.ndarray, np.ndarray]:
    if not rows:
        raise ContractError("normalization requires at least one row")
    width = len(rows[0])
    means: list[float] = []
    scales: list[float] = []
    for column in range(width):
        values = [row[column] for row in rows]
        mean = math.fsum(values) / len(values)
        variance = math.fsum((value - mean) ** 2 for value in values) / len(values)
        scale = math.sqrt(variance)
        if scale < 1e-8:
            scale = 1.0
        if abs(mean) > 100 or not 0 < scale <= 100:
            raise ContractError("normalization parameters exceed the inference artifact contract")
        means.append(mean)
        scales.append(scale)
    return np.asarray(means, dtype=np.float64), np.asarray(scales, dtype=np.float64)


def _weights_by_problem(catalog: dict[str, Any], knowledge_ids: list[str]) -> dict[str, np.ndarray]:
    index = {knowledge_id: position for position, knowledge_id in enumerate(knowledge_ids)}
    result: dict[str, np.ndarray] = {}
    for assignment in catalog["problemAssignments"]:
        weights = np.zeros(len(knowledge_ids), dtype=np.float64)
        for item in assignment["knowledge"]:
            weights[index[item["knowledgePointId"]]] = float(item["weight"])
        result[assignment["problemId"]] = weights
    return result


def _design(
    dataset: dict[str, Any], catalog: dict[str, Any]
) -> tuple[
    tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[dict[str, Any]], list[str]],
    np.ndarray,
    np.ndarray,
]:
    knowledge_ids = validate_catalog(catalog)
    actor_rows = {
        int(actor["actorIndex"]): _feature_vector(actor["actorFeatures"], ACTOR_FEATURE_IDS, "actor")
        for actor in dataset["actors"]
    }
    problem_rows_by_set = {
        problem["problemSetProblemId"]: problem for problem in dataset["problems"]
    }
    problem_features_by_set = {
        set_id: _feature_vector(problem["problemFeatures"], PROBLEM_FEATURE_IDS, "problem")
        for set_id, problem in problem_rows_by_set.items()
    }
    actor_means, actor_scales = _normalization(list(actor_rows.values()))
    problem_means, problem_scales = _normalization(list(problem_features_by_set.values()))
    weights_by_problem = _weights_by_problem(catalog, knowledge_ids)
    rows: list[np.ndarray] = []
    labels: list[float] = []
    metadata: list[dict[str, Any]] = []
    for observation in dataset["observations"]:
        actor_index = int(observation["actorIndex"])
        set_id = observation["problemSetProblemId"]
        problem = problem_rows_by_set.get(set_id)
        if actor_index not in actor_rows or problem is None:
            raise ContractError("training observation contains a dangling reference")
        actor = (np.asarray(actor_rows[actor_index]) - actor_means) / actor_scales
        problem_features = (np.asarray(problem_features_by_set[set_id]) - problem_means) / problem_scales
        knowledge = weights_by_problem.get(problem["problemId"])
        if knowledge is None:
            raise ContractError("catalog lacks a training problem assignment")
        rows.append(np.concatenate((actor, knowledge, -problem_features)))
        labels.append(1.0 if observation["passed"] else 0.0)
        metadata.append(
            {
                "actorIndex": actor_index,
                "problemSetProblemId": set_id,
                "problemId": problem["problemId"],
            }
        )
    return (
        np.vstack(rows),
        np.asarray(labels, dtype=np.float64),
        actor_means,
        actor_scales,
        metadata,
        knowledge_ids,
    ), problem_means, problem_scales


def _fit_matrix(design: np.ndarray, labels: np.ndarray, actor_count: int, knowledge_count: int) -> FitResult:
    width = design.shape[1]
    problem_offset = actor_count + knowledge_count
    penalties = np.full(width, 0.5, dtype=np.float64)
    penalties[actor_count:problem_offset] = 0.2

    def objective(parameters: np.ndarray) -> tuple[float, np.ndarray]:
        logits = design @ parameters
        loss = np.logaddexp(0.0, logits) - labels * logits
        value = float(np.mean(loss) + 0.5 * np.dot(penalties, parameters * parameters))
        probabilities = 1.0 / (1.0 + np.exp(-np.clip(logits, -700, 700)))
        gradient = design.T @ (probabilities - labels) / len(labels) + penalties * parameters
        return value, gradient

    initial = np.zeros(width, dtype=np.float64)
    result = minimize(
        fun=lambda value: objective(value)[0],
        x0=initial,
        jac=lambda value: objective(value)[1],
        method="L-BFGS-B",
        bounds=[(-10.0, 10.0)] * width,
        options={"maxiter": 2000, "ftol": 1e-14, "gtol": 1e-9, "maxls": 50},
    )
    if not result.success:
        raise ContractError(f"deterministic optimizer failed: {result.message}")
    parameters = np.asarray(result.x, dtype=np.float64)
    if not np.all(np.isfinite(parameters)) or np.max(np.abs(parameters)) > 10:
        raise ContractError("optimizer returned parameters outside the bounded contract")
    return FitResult(
        actor_weights=parameters[:actor_count],
        knowledge_biases=parameters[actor_count:problem_offset],
        problem_weights=parameters[problem_offset:],
        objective=float(result.fun),
        iterations=int(result.nit),
        converged=bool(result.success),
    )


def _sigmoid(value: float) -> float:
    if value >= 0:
        exponent = math.exp(-value)
        return 1 / (1 + exponent)
    exponent = math.exp(value)
    return exponent / (1 + exponent)


def _metrics(labels: np.ndarray, probabilities: np.ndarray) -> dict[str, float]:
    clipped = np.clip(probabilities, 1e-15, 1 - 1e-15)
    log_loss = float(-np.mean(labels * np.log(clipped) + (1 - labels) * np.log(1 - clipped)))
    brier = float(np.mean((labels - probabilities) ** 2))
    positives = probabilities[labels == 1]
    negatives = probabilities[labels == 0]
    if len(positives) and len(negatives):
        wins = math.fsum(
            1.0 if positive > negative else 0.5 if positive == negative else 0.0
            for positive in positives
            for negative in negatives
        )
        auc = wins / (len(positives) * len(negatives))
    else:
        auc = 0.5
    return {"logLoss": log_loss, "brierScore": brier, "rocAuc": auc}


def _cross_validation(
    design: np.ndarray,
    labels: np.ndarray,
    metadata: list[dict[str, Any]],
    actor_count: int,
    knowledge_count: int,
) -> dict[str, Any]:
    predicted = np.empty(len(labels), dtype=np.float64)
    baseline = np.empty(len(labels), dtype=np.float64)
    folds = []
    actors = np.asarray([int(item["actorIndex"]) for item in metadata])
    for fold in range(5):
        validation = np.asarray([(actor - 1) % 5 == fold for actor in actors], dtype=bool)
        training = ~validation
        if not validation.any() or not training.any():
            raise ContractError("actor-grouped cross-validation fold is empty")
        fitted = _fit_matrix(design[training], labels[training], actor_count, knowledge_count)
        parameters = np.concatenate((fitted.actor_weights, fitted.knowledge_biases, fitted.problem_weights))
        predicted[validation] = 1 / (1 + np.exp(-np.clip(design[validation] @ parameters, -700, 700)))
        prevalence = float(np.mean(labels[training]))
        baseline[validation] = prevalence
        folds.append(
            {
                "fold": fold + 1,
                "trainingObservations": int(training.sum()),
                "validationObservations": int(validation.sum()),
                "trainingActorModuloRule": "(actorIndex-1)%5 != fold-1",
            }
        )
    return {
        "method": "five_fold_actor_grouped",
        "folds": folds,
        "model": _metrics(labels, predicted),
        "constantPrevalenceBaseline": _metrics(labels, baseline),
    }


def _neumaier(values: list[float]) -> float:
    total = 0.0
    correction = 0.0
    for value in values:
        next_total = total + value
        if abs(total) >= abs(value):
            correction += (total - next_total) + value
        else:
            correction += (value - next_total) + total
        total = next_total
    return total + correction


def _evaluate(
    actor_values: list[float],
    problem_values: list[float],
    knowledge_weights: list[float],
    actor_means: list[float],
    actor_scales: list[float],
    problem_means: list[float],
    problem_scales: list[float],
    fit: FitResult,
) -> tuple[float, list[float]]:
    actor = [(value - mean) / scale for value, mean, scale in zip(actor_values, actor_means, actor_scales, strict=True)]
    problem = [(value - mean) / scale for value, mean, scale in zip(problem_values, problem_means, problem_scales, strict=True)]
    actor_linear = _neumaier([float(weight) * value for weight, value in zip(fit.actor_weights, actor, strict=True)])
    theta = [float(bias) + actor_linear for bias in fit.knowledge_biases]
    ability = _neumaier([weight * value for weight, value in zip(knowledge_weights, theta, strict=True)])
    difficulty = _neumaier([float(weight) * value for weight, value in zip(fit.problem_weights, problem, strict=True)])
    return _sigmoid(ability - difficulty), [_sigmoid(value) for value in theta]


def _uuid_v4_from_digest(digest: str) -> str:
    raw = bytearray(bytes.fromhex(digest)[:16])
    raw[6] = (raw[6] & 0x0F) | 0x40
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


def _source_tree_digest(project_root: Path) -> tuple[str, list[dict[str, str]]]:
    paths = [project_root / "pyproject.toml", project_root / "uv.lock"]
    paths.extend(sorted((project_root / "src").rglob("*.py")))
    paths.extend(sorted((project_root / "config").glob("*.json")))
    entries = []
    for path in paths:
        if not path.is_file():
            raise ContractError(f"trainer source input is missing: {path}")
        entries.append(
            {
                "path": str(path.relative_to(project_root)),
                "sha256": sha256_bytes(path.read_bytes()),
            }
        )
    return sha256_bytes(canonical_bytes(entries)), entries


def _git_commit(project_root: Path) -> str:
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=project_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if status.returncode != 0:
        raise ContractError("trainer project must be a Git repository")
    if status.stdout:
        raise ContractError("trainer tracked source must be committed before training")
    revision = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=project_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    commit = revision.stdout.decode("ascii", errors="strict").strip()
    if revision.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ContractError("trainer Git HEAD is not a canonical commit identity")
    return commit


def _validate_trained_at(value: str) -> None:
    if not TIMESTAMP_PATTERN.fullmatch(value):
        raise ContractError("trainedAt must be canonical UTC RFC3339 with at most microsecond precision")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ContractError("trainedAt is not a real timestamp") from error
    if parsed.isoformat().replace("+00:00", "Z") != value:
        raise ContractError("trainedAt is not canonical")


def train(
    *,
    project_root: Path,
    dataset_path: Path,
    catalog_path: Path,
    feature_schema_path: Path,
    output_dir: Path,
    trained_at: str,
) -> dict[str, Any]:
    _validate_trained_at(trained_at)
    dataset_raw = dataset_path.read_bytes()
    dataset = load_json_strict(dataset_path)
    if canonical_bytes(dataset) != dataset_raw or dataset.get("schema") != "ascendany.recommendation.training-dataset.v1":
        raise ContractError("training dataset must be canonical and use the v1 schema")
    catalog_raw = catalog_path.read_bytes()
    catalog = load_json_strict(catalog_path)
    if canonical_bytes(catalog) != catalog_raw:
        raise ContractError("knowledge catalog must be canonical")
    knowledge_ids = validate_catalog(catalog)
    feature_schema_raw = feature_schema_path.read_bytes()
    feature_schema = load_json_strict(feature_schema_path)
    if canonical_bytes(feature_schema) != feature_schema_raw:
        raise ContractError("feature schema bytes are not canonical")
    actor_ids = [item["id"] for item in feature_schema.get("actorFeatures", [])]
    problem_ids = [item["id"] for item in feature_schema.get("problemFeatures", [])]
    if actor_ids != ACTOR_FEATURE_IDS or problem_ids != PROBLEM_FEATURE_IDS:
        raise ContractError("feature schema order differs from the implemented trainer boundary")
    feature_schema_sha256 = sha256_bytes(feature_schema_raw)

    design_result, problem_means, problem_scales = _design(dataset, catalog)
    design, labels, actor_means, actor_scales, metadata, derived_knowledge_ids = design_result
    if derived_knowledge_ids != knowledge_ids:
        raise AssertionError("catalog identities changed while building the design")
    fitted = _fit_matrix(design, labels, len(actor_ids), len(knowledge_ids))
    parameters_vector = np.concatenate((fitted.actor_weights, fitted.knowledge_biases, fitted.problem_weights))
    training_probabilities = 1 / (1 + np.exp(-np.clip(design @ parameters_vector, -700, 700)))
    validation = _cross_validation(design, labels, metadata, len(actor_ids), len(knowledge_ids))

    source_tree_sha256, source_entries = _source_tree_digest(project_root.resolve())
    git_commit = _git_commit(project_root.resolve())
    provenance = {
        "schema": PROVENANCE_SCHEMA,
        "input": {
            "trainingDatasetSha256": sha256_bytes(dataset_raw),
            "snapshotSha256": dataset["source"]["snapshotSha256"],
            "legacyExtractSha256": dataset["source"]["legacyExtractSha256"],
            "taxonomySha256": dataset["source"]["taxonomySha256"],
            "problemSetId": dataset["source"]["problemSetId"],
            "observationCount": len(labels),
            "positiveObservationCount": int(labels.sum()),
        },
        "contracts": {
            "featureSchemaSha256": feature_schema_sha256,
            "knowledgeCatalogSha256": sha256_bytes(catalog_raw),
            "algorithm": ALGORITHM,
            "inferenceContract": INFERENCE_CONTRACT,
        },
        "trainer": {
            "implementation": "ascendany-recommendation-trainer/0.1.0",
            "gitCommit": git_commit,
            "sourceTreeSha256": source_tree_sha256,
            "sourceEntries": source_entries,
            "execution": "deterministic_cpu_float64_single_thread",
            "optimizer": "scipy_lbfgsb_full_batch",
            "parameterBounds": [-10, 10],
            "regularization": {
                "actorFeatureWeightsL2": 0.5,
                "knowledgeBiasesL2": 0.2,
                "problemFeatureWeightsL2": 0.5,
            },
            "crossValidation": "five_fold_actor_grouped",
        },
    }
    provenance_raw = canonical_bytes(provenance)
    provenance_sha256 = sha256_bytes(provenance_raw)

    parameters = {
        "actorNormalization": {"means": actor_means.tolist(), "scales": actor_scales.tolist()},
        "problemNormalization": {"means": problem_means.tolist(), "scales": problem_scales.tolist()},
        "knowledgeParameters": [
            {
                "knowledgePointId": knowledge_id,
                "actorFeatureWeights": fitted.actor_weights.tolist(),
                "bias": float(bias),
            }
            for knowledge_id, bias in zip(knowledge_ids, fitted.knowledge_biases, strict=True)
        ],
        "problemFeatureWeights": fitted.problem_weights.tolist(),
        "difficultyBias": 0,
        "discrimination": 1,
    }
    parameter_sha256 = sha256_bytes(canonical_bytes(parameters))

    actors_by_index = {int(item["actorIndex"]): item for item in dataset["actors"]}
    problems_by_set = {item["problemSetProblemId"]: item for item in dataset["problems"]}
    weights_by_problem = _weights_by_problem(catalog, knowledge_ids)
    ordered_examples = sorted(
        range(len(metadata)), key=lambda index: (training_probabilities[index], metadata[index]["actorIndex"], metadata[index]["problemId"])
    )
    selected_indices = [ordered_examples[0], ordered_examples[len(ordered_examples) // 2], ordered_examples[-1]]
    vector_ids = ["training_low_probability", "training_median_probability", "training_high_probability"]
    golden_vectors = []
    for vector_id, example_index in zip(vector_ids, selected_indices, strict=True):
        meta = metadata[example_index]
        actor_items = actors_by_index[meta["actorIndex"]]["actorFeatures"]
        problem_items = problems_by_set[meta["problemSetProblemId"]]["problemFeatures"]
        actor_values = [float(item["value"]) for item in actor_items]
        problem_values = [float(item["value"]) for item in problem_items]
        knowledge_weights = weights_by_problem[meta["problemId"]].tolist()
        probability, mastery = _evaluate(
            actor_values,
            problem_values,
            knowledge_weights,
            actor_means.tolist(),
            actor_scales.tolist(),
            problem_means.tolist(),
            problem_scales.tolist(),
            fitted,
        )
        golden_vectors.append(
            {
                "id": vector_id,
                "input": {
                    "featureSchemaSha256": feature_schema_sha256,
                    "knowledgeCatalogSha256": sha256_bytes(catalog_raw),
                    "actorFeatures": actor_items,
                    "problemFeatures": problem_items,
                    "knowledgeWeights": [
                        {"knowledgePointId": knowledge_id, "weight": weight}
                        for knowledge_id, weight in zip(knowledge_ids, knowledge_weights, strict=True)
                    ],
                },
                "expected": {
                    "probability": probability,
                    "knowledgeMastery": [
                        {"knowledgePointId": knowledge_id, "probability": value}
                        for knowledge_id, value in zip(knowledge_ids, mastery, strict=True)
                    ],
                },
            }
        )
    golden_sha256 = sha256_bytes(canonical_bytes(golden_vectors))
    model_id = _uuid_v4_from_digest(provenance_sha256)
    artifact = {
        "schema": MODEL_SCHEMA,
        "manifest": {
            "modelId": model_id,
            "purpose": "production",
            "trainedAt": trained_at,
            "algorithm": ALGORITHM,
            "inferenceContract": INFERENCE_CONTRACT,
            "trainingProvenanceSha256": provenance_sha256,
            "featureSchemaSha256": feature_schema_sha256,
            "knowledgeCatalogSha256": sha256_bytes(catalog_raw),
            "parameterSha256": parameter_sha256,
            "goldenVectorsSha256": golden_sha256,
            "actorFeatureIds": actor_ids,
            "problemFeatureIds": problem_ids,
            "knowledgePointIds": knowledge_ids,
        },
        "parameters": parameters,
        "goldenVectors": golden_vectors,
    }
    artifact_raw = canonical_bytes(artifact)
    artifact_sha256 = sha256_bytes(artifact_raw)

    output_dir = output_dir.resolve()
    model_path = output_dir / "ascendany.recommendation.inference-model.v1.json"
    catalog_output_path = output_dir / "ascendany.knowledge-catalog.recommendation.v1.json"
    provenance_path = output_dir / "ascendany.recommendation.training-input-provenance.v1.json"
    trainer_report_path = output_dir / "trainer-report.v1.json"
    write_immutable(model_path, artifact_raw)
    write_immutable(catalog_output_path, catalog_raw)
    write_immutable(provenance_path, provenance_raw)
    trainer_report = {
        "schema": TRAINER_REPORT_SCHEMA,
        "trainingDataset": {
            "path": str(dataset_path.resolve()),
            "sha256": sha256_bytes(dataset_raw),
            "snapshotSha256": dataset["source"]["snapshotSha256"],
            "legacyExtractSha256": dataset["source"]["legacyExtractSha256"],
            "deidentified": True,
        },
        "model": {
            "path": model_path.name,
            "sha256": artifact_sha256,
            "sizeBytes": len(artifact_raw),
            "mode": "0644",
            "modelId": model_id,
            "purpose": "production",
            "parameterSha256": parameter_sha256,
            "goldenVectorsSha256": golden_sha256,
        },
        "knowledgeCatalog": {
            "path": catalog_output_path.name,
            "sha256": sha256_bytes(catalog_raw),
            "knowledgePointCount": len(knowledge_ids),
            "problemAssignmentCount": len(catalog["problemAssignments"]),
        },
        "trainingProvenance": {"path": provenance_path.name, "sha256": provenance_sha256},
        "training": {
            "observationCount": len(labels),
            "positiveObservationCount": int(labels.sum()),
            "objective": fitted.objective,
            "optimizerIterations": fitted.iterations,
            "optimizerConverged": fitted.converged,
            "inSample": _metrics(labels, training_probabilities),
            "crossValidation": validation,
        },
        "contractChecks": {
            "canonicalArtifact": True,
            "canonicalCatalog": True,
            "canonicalProvenance": True,
            "subdocumentDigests": True,
            "goldenVectorCount": len(golden_vectors),
        },
    }
    trainer_report_raw = canonical_bytes(trainer_report)
    write_immutable(trainer_report_path, trainer_report_raw)
    checksums = "".join(
        f"{digest}  {name}\n"
        for name, digest in sorted(
            {
                model_path.name: artifact_sha256,
                catalog_output_path.name: sha256_bytes(catalog_raw),
                provenance_path.name: provenance_sha256,
                trainer_report_path.name: sha256_bytes(trainer_report_raw),
            }.items()
        )
    ).encode("ascii")
    write_immutable(output_dir / "SHA256SUMS", checksums)
    return {
        "outputDir": str(output_dir),
        "modelPath": str(model_path),
        "modelSha256": artifact_sha256,
        "catalogPath": str(catalog_output_path),
        "catalogSha256": sha256_bytes(catalog_raw),
        "provenancePath": str(provenance_path),
        "provenanceSha256": provenance_sha256,
        "trainerReportPath": str(trainer_report_path),
    }
