from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from .canonical import ContractError, canonical_bytes, load_json_strict, sha256_bytes, write_immutable


CATALOG_SCHEMA = "ascendany.knowledge_catalog.recommendation.v1"
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def exact_equal_weights(knowledge_ids: list[str], digits: int = 16) -> list[dict[str, str]]:
    if not knowledge_ids or knowledge_ids != sorted(set(knowledge_ids)):
        raise ContractError("knowledge assignment identities must be nonempty, unique, and sorted")
    scale = 10**digits
    quotient, _ = divmod(scale, len(knowledge_ids))
    units = [quotient] * len(knowledge_ids)
    units[-1] = scale - sum(units[:-1])

    def render(value: int) -> str:
        if value == scale:
            return "1"
        return "0." + str(value).rjust(digits, "0").rstrip("0")

    result = [
        {"knowledgePointId": knowledge_id, "weight": render(value)}
        for knowledge_id, value in zip(knowledge_ids, units, strict=True)
    ]
    if sum(Decimal(item["weight"]) for item in result) != Decimal(1):
        raise AssertionError("exact catalog weights do not sum to one")
    return result


def validate_catalog(document: Any) -> list[str]:
    if not isinstance(document, dict) or set(document) != {"taxonomyId", "knowledgePoints", "problemAssignments"}:
        raise ContractError("knowledge catalog must be a closed three-field object")
    taxonomy_id = document["taxonomyId"]
    if not isinstance(taxonomy_id, str) or not KEY_PATTERN.fullmatch(taxonomy_id):
        raise ContractError("knowledge catalog taxonomyId is invalid")
    points = document["knowledgePoints"]
    if not isinstance(points, list) or not 1 <= len(points) <= 1024:
        raise ContractError("knowledge catalog point count is invalid")
    point_ids: list[str] = []
    prerequisite_by_id: dict[str, list[str]] = {}
    for point in points:
        if not isinstance(point, dict) or set(point) != {"id", "label", "description", "prerequisiteIds"}:
            raise ContractError("knowledge point fields are invalid")
        point_id = point["id"]
        if not isinstance(point_id, str) or not KEY_PATTERN.fullmatch(point_id):
            raise ContractError("knowledge point identity is invalid")
        if not isinstance(point["label"], str) or not point["label"].strip() or len(point["label"].encode()) > 256:
            raise ContractError(f"knowledge point {point_id!r} label is invalid")
        if not isinstance(point["description"], str) or not point["description"].strip() or len(point["description"].encode()) > 4096:
            raise ContractError(f"knowledge point {point_id!r} description is invalid")
        prerequisites = point["prerequisiteIds"]
        if not isinstance(prerequisites, list) or prerequisites != sorted(set(prerequisites)) or point_id in prerequisites:
            raise ContractError(f"knowledge point {point_id!r} prerequisites are invalid")
        point_ids.append(point_id)
        prerequisite_by_id[point_id] = prerequisites
    if point_ids != sorted(set(point_ids)):
        raise ContractError("knowledge points must be strictly sorted by ID")
    point_set = set(point_ids)
    state: dict[str, int] = {}

    def visit(point_id: str) -> None:
        if state.get(point_id) == 1:
            raise ContractError("knowledge prerequisite graph contains a cycle")
        if state.get(point_id) == 2:
            return
        state[point_id] = 1
        for prerequisite in prerequisite_by_id[point_id]:
            if prerequisite not in point_set:
                raise ContractError(f"knowledge point {point_id!r} references a missing prerequisite")
            visit(prerequisite)
        state[point_id] = 2

    for point_id in point_ids:
        visit(point_id)

    assignments = document["problemAssignments"]
    if not isinstance(assignments, list):
        raise ContractError("problemAssignments must be an array")
    identities: list[tuple[str, str, str]] = []
    for assignment in assignments:
        if not isinstance(assignment, dict) or set(assignment) != {"platform", "problemId", "problemFactSha256", "knowledge"}:
            raise ContractError("problem assignment fields are invalid")
        if assignment["platform"] != "pintia" or not isinstance(assignment["problemId"], str):
            raise ContractError("problem assignment source identity is invalid")
        if not isinstance(assignment["problemFactSha256"], str) or not SHA256_PATTERN.fullmatch(assignment["problemFactSha256"]):
            raise ContractError("problem assignment fact digest is invalid")
        weights = assignment["knowledge"]
        if not isinstance(weights, list) or not weights:
            raise ContractError("problem assignment knowledge is empty")
        weight_ids: list[str] = []
        total = Decimal(0)
        for weight in weights:
            if not isinstance(weight, dict) or set(weight) != {"knowledgePointId", "weight"}:
                raise ContractError("problem assignment weight fields are invalid")
            knowledge_id = weight["knowledgePointId"]
            raw_weight = weight["weight"]
            if knowledge_id not in point_set or not isinstance(raw_weight, str):
                raise ContractError("problem assignment weight reference is invalid")
            try:
                parsed = Decimal(raw_weight)
            except Exception as error:
                raise ContractError("problem assignment weight is not decimal") from error
            if parsed <= 0 or parsed > 1 or (raw_weight != "1" and not re.fullmatch(r"0\.[0-9]*[1-9]", raw_weight)):
                raise ContractError("problem assignment weight is not canonical in (0,1]")
            total += parsed
            weight_ids.append(knowledge_id)
        if weight_ids != sorted(set(weight_ids)) or total != 1:
            raise ContractError("problem assignment knowledge must be sorted, unique, and sum exactly to one")
        identities.append((assignment["platform"], assignment["problemId"], assignment["problemFactSha256"]))
    if identities != sorted(set(identities)):
        raise ContractError("problem assignments must be strictly sorted by source identity")
    return point_ids


def build_catalog(*, dataset_path: Path, taxonomy_path: Path, output: Path) -> dict[str, Any]:
    dataset = load_json_strict(dataset_path)
    taxonomy = load_json_strict(taxonomy_path)
    if not isinstance(dataset, dict) or dataset.get("schema") != "ascendany.recommendation.training-dataset.v1":
        raise ContractError("training dataset schema is invalid")
    if not isinstance(taxonomy, dict) or taxonomy.get("schema") != "ascendany.recommendation.legacy-tag-taxonomy.v1":
        raise ContractError("taxonomy source schema is invalid")
    points = taxonomy.get("knowledgePoints")
    if not isinstance(points, list):
        raise ContractError("taxonomy source lacks knowledge points")
    catalog_points = [
        {
            "id": point["id"],
            "label": point["label"],
            "description": point["description"],
            "prerequisiteIds": point["prerequisiteIds"],
        }
        for point in points
    ]
    assignments = []
    for problem in dataset["problems"]:
        assignments.append(
            {
                "platform": "pintia",
                "problemId": problem["problemId"],
                "problemFactSha256": problem["problemFactSha256"],
                "knowledge": exact_equal_weights(problem["knowledgePointIds"]),
            }
        )
    assignments.sort(key=lambda item: (item["platform"], item["problemId"], item["problemFactSha256"]))
    problem_set_id = dataset["source"]["problemSetId"]
    document = {
        "taxonomyId": f"pintia_{problem_set_id}_legacy_tags_v1",
        "knowledgePoints": catalog_points,
        "problemAssignments": assignments,
    }
    knowledge_ids = validate_catalog(document)
    raw = canonical_bytes(document)
    write_immutable(output, raw)
    return {
        "path": str(output.resolve()),
        "sha256": sha256_bytes(raw),
        "knowledgePointIds": knowledge_ids,
        "document": document,
    }

