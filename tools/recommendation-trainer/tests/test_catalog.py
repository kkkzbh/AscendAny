from __future__ import annotations

from decimal import Decimal

import pytest

from ascendany_recommendation_trainer.canonical import ContractError
from ascendany_recommendation_trainer.catalog import exact_equal_weights, validate_catalog


def test_exact_equal_weights_are_canonical_and_sum_to_one() -> None:
    weights = exact_equal_weights(["a", "b", "c"])
    assert weights == [
        {"knowledgePointId": "a", "weight": "0.3333333333333333"},
        {"knowledgePointId": "b", "weight": "0.3333333333333333"},
        {"knowledgePointId": "c", "weight": "0.3333333333333334"},
    ]
    assert sum(Decimal(item["weight"]) for item in weights) == Decimal(1)


def test_catalog_validator_rejects_a_prerequisite_cycle() -> None:
    document = {
        "taxonomyId": "test",
        "knowledgePoints": [
            {"id": "a", "label": "A", "description": "A point", "prerequisiteIds": ["b"]},
            {"id": "b", "label": "B", "description": "B point", "prerequisiteIds": ["a"]},
        ],
        "problemAssignments": [],
    }
    with pytest.raises(ContractError, match="cycle"):
        validate_catalog(document)


def test_catalog_validator_accepts_exact_assignment() -> None:
    document = {
        "taxonomyId": "test",
        "knowledgePoints": [
            {"id": "a", "label": "A", "description": "A point", "prerequisiteIds": []},
            {"id": "b", "label": "B", "description": "B point", "prerequisiteIds": ["a"]},
        ],
        "problemAssignments": [
            {
                "platform": "pintia",
                "problemId": "123",
                "problemFactSha256": "1" * 64,
                "knowledge": exact_equal_weights(["a", "b"]),
            }
        ],
    }
    assert validate_catalog(document) == ["a", "b"]

