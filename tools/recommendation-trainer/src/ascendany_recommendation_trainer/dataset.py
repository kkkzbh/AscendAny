from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from .canonical import (
    ContractError,
    canonical_bytes,
    load_json_strict,
    sha256_bytes,
    write_immutable,
)


DATASET_SCHEMA = "ascendany.recommendation.training-dataset.v1"
SNAPSHOT_SCHEMA = "ascendany.pintia.snapshot.v2"
ACCEPTED_VERDICT = "ACCEPTED"

ACTOR_FEATURE_IDS = [
    "log1p_rating",
    "knowledge_value",
    "knowledge_present",
    "accuracy_value",
    "accuracy_present",
    "quality_value",
    "quality_present",
    "flexibility_value",
    "flexibility_present",
    "proficiency_value",
    "proficiency_present",
    "log1p_exam_count",
    "log1p_rating_history_count",
]

PROBLEM_FEATURE_IDS = [
    "actor_acceptance_rate",
    "submission_acceptance_rate",
    "log1p_participant_count",
    "log1p_submission_count",
    "log1p_accepted_actor_count",
    "log1p_accepted_submission_count",
    "log1p_attempting_actor_count",
    "log1p_max_score_value",
    "max_score_present",
    "log1p_time_limit_ms_value",
    "time_limit_ms_present",
    "log1p_memory_limit_bytes_value",
    "memory_limit_bytes_present",
]


def _require_object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError(f"{label} must be an object")
    return value


def _require_list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise ContractError(f"{label} must be an array")
    return value


def _as_float(value: Any, label: str) -> float:
    if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
        raise ContractError(f"{label} must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ContractError(f"{label} must be finite")
    return result


def _as_nonnegative_int(value: Any, label: str) -> int:
    numeric = _as_float(value, label)
    integer = int(numeric)
    if numeric != integer or integer < 0:
        raise ContractError(f"{label} must be a nonnegative integer")
    return integer


def _go_round(value: float) -> int:
    if value >= 0:
        return math.floor(value + 0.5)
    return math.ceil(value - 0.5)


def _round6(value: float) -> float:
    if value == 0:
        return 0.0
    return _go_round(value * 1_000_000) / 1_000_000


def _quantile_sorted(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    position = (len(values) - 1) * percentile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return values[lower]
    weight = position - lower
    return values[lower] * (1 - weight) + values[upper] * weight


def _median(values: Iterable[float]) -> float:
    ordered = sorted(values)
    return _quantile_sorted(ordered, 0.5)


def _percentile_scores(raw: dict[int, float], low: float = 0.05, high: float = 0.95) -> dict[int, float]:
    if not raw:
        return {}
    ordered = sorted(raw.values())
    lower = _quantile_sorted(ordered, low)
    upper = _quantile_sorted(ordered, high)
    clipped_by_actor = {actor: max(lower, min(upper, value)) for actor, value in raw.items()}
    clipped = sorted(clipped_by_actor.values())
    result: dict[int, float] = {}
    for actor, value in clipped_by_actor.items():
        less = sum(candidate < value for candidate in clipped)
        equal = sum(candidate == value for candidate in clipped)
        result[actor] = _round6((less + 0.5 * equal) / len(clipped) * 100)
    return result


def _parse_instant(value: Any, label: str) -> datetime:
    if not isinstance(value, str):
        raise ContractError(f"{label} must be an RFC3339 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ContractError(f"{label} is not a valid RFC3339 timestamp") from error
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise ContractError(f"{label} must use UTC")
    return parsed


def _expected_rank(candidate: float, opponents: list[int]) -> float:
    return 1 + math.fsum(1 / (1 + math.pow(10, (candidate - opponent) / 400)) for opponent in opponents)


def _performance(target_rank: float, opponents: list[int]) -> float:
    low = -2000.0
    high = 8000.0
    for _ in range(30):
        middle = (low + high) / 2
        if _expected_rank(middle, opponents) < target_rank:
            high = middle
        else:
            low = middle
    return (low + high) / 2


def _fresh_ratings(actor_indices: list[int], ranks: dict[int, int]) -> dict[int, int]:
    initial = 800
    old = {actor: initial for actor in actor_indices}
    deltas: dict[int, float] = {}
    for actor in actor_indices:
        opponents = [old[other] for other in actor_indices if other != actor]
        seed = _expected_rank(float(initial), opponents)
        target_rank = math.sqrt(seed * ranks[actor])
        deltas[actor] = (_performance(target_rank, opponents) - initial) / 2
    inc1 = (-1 - math.fsum(deltas.values())) / len(actor_indices)
    deltas = {actor: value + inc1 for actor, value in deltas.items()}
    top_n = min(len(actor_indices), max(1, int(4 * math.sqrt(len(actor_indices)))))
    top = sorted(actor_indices)[:top_n]
    top_sum = math.fsum(deltas[actor] for actor in top)
    inc2 = max(-10.0, min(0.0, -top_sum / top_n))
    return {actor: max(0, initial + _go_round(deltas[actor] + inc2)) for actor in actor_indices}


def _feature_values(ids: list[str], values: list[float]) -> list[dict[str, Any]]:
    if len(ids) != len(values):
        raise AssertionError("feature identities and values differ in length")
    for value in values:
        if not math.isfinite(value):
            raise ContractError("derived feature is non-finite")
    return [{"featureId": feature_id, "value": value} for feature_id, value in zip(ids, values, strict=True)]


def _problem_fact(problem: dict[str, Any]) -> tuple[dict[str, Any], str]:
    fact = {
        "platform": "pintia",
        "problemId": problem["problemId"],
        "title": problem["title"],
        "contentHtml": problem["contentHtml"],
        "maxScore": problem["maxScore"],
        "timeLimitMs": problem["timeLimitMs"],
        "memoryLimitBytes": problem["memoryLimitBytes"],
    }
    return fact, sha256_bytes(canonical_bytes(fact))


def _derive_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    if snapshot.get("schema") != SNAPSHOT_SCHEMA:
        raise ContractError(f"snapshot schema must equal {SNAPSHOT_SCHEMA!r}")
    exam = _require_object(snapshot.get("exam"), "snapshot.exam")
    problems = [_require_object(value, "snapshot.problems[]") for value in _require_list(snapshot.get("problems"), "snapshot.problems")]
    participants = [_require_object(value, "snapshot.participants[]") for value in _require_list(snapshot.get("participants"), "snapshot.participants")]
    submissions = [_require_object(value, "snapshot.submissions[]") for value in _require_list(snapshot.get("submissions"), "snapshot.submissions")]
    if (len(problems), len(participants), len(submissions)) != (15, 35, 624):
        raise ContractError("authoritative target snapshot must contain 15 problems, 35 participants, and 624 submissions")

    problem_by_set_id: dict[str, dict[str, Any]] = {}
    problem_by_id: dict[str, dict[str, Any]] = {}
    for problem in problems:
        set_id = problem.get("problemSetProblemId")
        problem_id = problem.get("problemId")
        if not isinstance(set_id, str) or not isinstance(problem_id, str) or set_id in problem_by_set_id or problem_id in problem_by_id:
            raise ContractError("snapshot problem identities are missing or duplicated")
        problem_by_set_id[set_id] = problem
        problem_by_id[problem_id] = problem

    sorted_user_ids = sorted(participant.get("userId") for participant in participants)
    if not all(isinstance(value, str) for value in sorted_user_ids) or len(set(sorted_user_ids)) != len(sorted_user_ids):
        raise ContractError("snapshot participant identities are missing or duplicated")
    actor_by_user = {user_id: index + 1 for index, user_id in enumerate(sorted_user_ids)}
    participant_by_user = {participant["userId"]: participant for participant in participants}
    if set(participant_by_user) != set(actor_by_user):
        raise ContractError("snapshot participant identities are ambiguous")

    accepted_problems = {actor: set() for actor in actor_by_user.values()}
    submissions_by_actor: dict[int, list[dict[str, Any]]] = {actor: [] for actor in actor_by_user.values()}
    submissions_by_problem: dict[str, list[dict[str, Any]]] = {problem_id: [] for problem_id in problem_by_set_id}
    observed_pairs: set[tuple[int, str]] = set()
    accepted_pairs: set[tuple[int, str]] = set()
    for participant in participants:
        actor = actor_by_user[participant["userId"]]
        ranking = participant.get("ranking")
        if ranking is None:
            raise ContractError("the target training snapshot requires a ranking for every participant")
        ranking = _require_object(ranking, "participant.ranking")
        for result in _require_list(ranking.get("problemResults"), "participant.ranking.problemResults"):
            result = _require_object(result, "ranking problem result")
            set_id = result.get("problemSetProblemId")
            if set_id not in problem_by_set_id:
                raise ContractError("ranking result references an unknown problem")
            pair = (actor, set_id)
            if pair in observed_pairs:
                raise ContractError("ranking result duplicates an actor/problem observation")
            observed_pairs.add(pair)
            if result.get("passed") is True:
                accepted_problems[actor].add(set_id)
                accepted_pairs.add(pair)

    seen_submission_ids: set[str] = set()
    for submission in submissions:
        submission_id = submission.get("submissionId")
        user_id = submission.get("userId")
        set_id = submission.get("problemSetProblemId")
        if not isinstance(submission_id, str) or submission_id in seen_submission_ids:
            raise ContractError("snapshot submission identity is missing or duplicated")
        seen_submission_ids.add(submission_id)
        if user_id not in actor_by_user or set_id not in problem_by_set_id:
            raise ContractError("snapshot submission contains a dangling reference")
        actor = actor_by_user[user_id]
        _parse_instant(submission.get("submittedAt"), "submission.submittedAt")
        submissions_by_actor[actor].append(submission)
        submissions_by_problem[set_id].append(submission)
        observed_pairs.add((actor, set_id))
        if submission.get("verdict") == ACCEPTED_VERDICT:
            accepted_problems[actor].add(set_id)
            accepted_pairs.add((actor, set_id))

    for actor in submissions_by_actor:
        submissions_by_actor[actor].sort(
            key=lambda item: (_parse_instant(item["submittedAt"], "submission.submittedAt"), item["submissionId"])
        )

    best_runtime: dict[int, dict[str, int]] = {}
    for actor, values in submissions_by_actor.items():
        for submission in values:
            if submission.get("verdict") != ACCEPTED_VERDICT or submission.get("timeMs") is None:
                continue
            set_id = submission["problemSetProblemId"]
            runtime = _as_nonnegative_int(submission["timeMs"], "submission.timeMs")
            current = best_runtime.setdefault(actor, {}).get(set_id)
            if current is None or runtime < current:
                best_runtime[actor][set_id] = runtime
    problem_runtime_medians: dict[str, float] = {}
    for set_id in problem_by_set_id:
        values = [by_problem[set_id] for by_problem in best_runtime.values() if set_id in by_problem]
        if values:
            problem_runtime_medians[set_id] = _median(float(value) for value in values)

    raw_metrics: dict[str, dict[int, float]] = {
        "knowledge": {},
        "accuracy": {},
        "quality": {},
        "flexibility": {},
        "proficiency": {},
    }
    ranks: dict[int, int] = {}
    total_score = None if exam.get("totalScore") is None else _as_float(exam["totalScore"], "exam.totalScore")
    for user_id in sorted_user_ids:
        actor = actor_by_user[user_id]
        participant = participant_by_user[user_id]
        ranking = _require_object(participant["ranking"], "participant.ranking")
        ranks[actor] = _as_nonnegative_int(ranking.get("rank"), "participant.ranking.rank")
        if ranks[actor] <= 0:
            raise ContractError("participant rank must be positive")
        accepted_count = len(accepted_problems[actor])
        knowledge = accepted_count / max(1, len(problems))
        total = ranking.get("totalScore")
        fallback_score = float(accepted_count)
        if total is not None:
            fallback_score = _as_float(total, "participant.ranking.totalScore")
            if total_score is not None and total_score > 0:
                knowledge = fallback_score / total_score
        raw_metrics["knowledge"][actor] = knowledge
        actor_submissions = submissions_by_actor[actor]
        if actor_submissions:
            raw_metrics["accuracy"][actor] = accepted_count / len(actor_submissions)
            distinct = {submission["problemSetProblemId"] for submission in actor_submissions}
            switches = sum(
                left["problemSetProblemId"] != right["problemSetProblemId"]
                for left, right in zip(actor_submissions, actor_submissions[1:])
            )
            switch_rate = switches / (len(actor_submissions) - 1) if len(actor_submissions) > 1 else 0.0
            efficiency = accepted_count / len(actor_submissions)
            coverage = len(distinct) / max(1, len(problems))
            raw_metrics["flexibility"][actor] = efficiency * (0.5 + 0.5 * switch_rate) * (0.5 + 0.5 * coverage)
        ratios = [
            max(1e-9, runtime / problem_runtime_medians[set_id])
            for set_id, runtime in best_runtime.get(actor, {}).items()
            if problem_runtime_medians.get(set_id, 0) > 0
        ]
        if ratios:
            raw_metrics["quality"][actor] = 1 / _median(ratios)
        time_used = ranking.get("timeUsedSeconds")
        minutes = _as_float(time_used, "participant.ranking.timeUsedSeconds") / 60 if time_used is not None else 0.0
        if minutes > 0:
            raw_metrics["proficiency"][actor] = fallback_score / minutes

    scored_metrics = {name: _percentile_scores(values) for name, values in raw_metrics.items()}
    actor_indices = sorted(actor_by_user.values())
    ratings = _fresh_ratings(actor_indices, ranks)
    derived_actors: list[dict[str, Any]] = []
    for actor in actor_indices:
        values: list[float] = [math.log1p(ratings[actor])]
        for name in ("knowledge", "accuracy", "quality", "flexibility", "proficiency"):
            value = scored_metrics[name].get(actor)
            values.extend((0.0, 0.0) if value is None else (value, 1.0))
        values.extend((math.log1p(1), math.log1p(1)))
        derived_actors.append({"actorIndex": actor, "actorFeatures": _feature_values(ACTOR_FEATURE_IDS, values)})

    derived_problems: list[dict[str, Any]] = []
    for set_id, problem in sorted(problem_by_set_id.items()):
        problem_submissions = submissions_by_problem[set_id]
        attempting = {actor_by_user[submission["userId"]] for submission in problem_submissions}
        accepted_submissions = [submission for submission in problem_submissions if submission.get("verdict") == ACCEPTED_VERDICT]
        accepted_actors = {actor_by_user[submission["userId"]] for submission in accepted_submissions}
        max_score = None if problem.get("maxScore") is None else _as_float(problem["maxScore"], "problem.maxScore")
        time_limit = None if problem.get("timeLimitMs") is None else _as_nonnegative_int(problem["timeLimitMs"], "problem.timeLimitMs")
        memory_limit = None if problem.get("memoryLimitBytes") is None else _as_nonnegative_int(problem["memoryLimitBytes"], "problem.memoryLimitBytes")
        values = [
            len(accepted_actors) / len(attempting) if attempting else 0.0,
            len(accepted_submissions) / len(problem_submissions) if problem_submissions else 0.0,
            math.log1p(len(participants)),
            math.log1p(len(problem_submissions)),
            math.log1p(len(accepted_actors)),
            math.log1p(len(accepted_submissions)),
            math.log1p(len(attempting)),
            math.log1p(max_score) if max_score is not None else 0.0,
            1.0 if max_score is not None else 0.0,
            math.log1p(time_limit) if time_limit is not None else 0.0,
            1.0 if time_limit is not None else 0.0,
            math.log1p(memory_limit) if memory_limit is not None else 0.0,
            1.0 if memory_limit is not None else 0.0,
        ]
        _, fact_sha256 = _problem_fact(problem)
        derived_problems.append(
            {
                "problemSetProblemId": set_id,
                "problemId": problem["problemId"],
                "title": problem["title"],
                "maxScore": problem["maxScore"],
                "problemFactSha256": fact_sha256,
                "problemFeatures": _feature_values(PROBLEM_FEATURE_IDS, values),
                "metrics": {
                    "participantCount": len(participants),
                    "submissionCount": len(problem_submissions),
                    "acceptedSubmissionCount": len(accepted_submissions),
                    "attemptingActorCount": len(attempting),
                    "acceptedActorCount": len(accepted_actors),
                },
            }
        )

    observations = [
        {"actorIndex": actor, "problemSetProblemId": set_id, "passed": (actor, set_id) in accepted_pairs}
        for actor, set_id in sorted(observed_pairs)
    ]
    if len(observations) != 211 or sum(bool(item["passed"]) for item in observations) != 106:
        raise ContractError("target snapshot observation cardinality differs from the reviewed 211/106 boundary")
    return {
        "actors": derived_actors,
        "problems": derived_problems,
        "observations": observations,
        "sourceCounts": {
            "problemCount": len(problems),
            "participantCount": len(participants),
            "submissionCount": len(submissions),
            "observationCount": len(observations),
            "positiveObservationCount": sum(bool(item["passed"]) for item in observations),
        },
    }


def _bind_legacy(derived: dict[str, Any], legacy: dict[str, Any], taxonomy: dict[str, Any]) -> None:
    if legacy.get("schema") != "ascendany.recommendation.legacy-extract.v1":
        raise ContractError("legacy extract schema is invalid")
    mappings = {
        item["sourceTag"]: item["knowledgePointId"]
        for item in _require_list(taxonomy.get("tagMappings"), "taxonomy.tagMappings")
        if isinstance(item, dict) and isinstance(item.get("sourceTag"), str) and isinstance(item.get("knowledgePointId"), str)
    }
    overrides: dict[str, list[str]] = {}
    for item in _require_list(taxonomy.get("problemOverrides"), "taxonomy.problemOverrides"):
        item = _require_object(item, "taxonomy.problemOverrides[]")
        problem_id = item.get("problemId")
        knowledge_ids = item.get("knowledgePointIds")
        reason = item.get("reason")
        if not isinstance(problem_id, str) or not isinstance(knowledge_ids, list) or not knowledge_ids or knowledge_ids != sorted(set(knowledge_ids)) or not isinstance(reason, str) or not reason.strip():
            raise ContractError("taxonomy problem override is invalid")
        if problem_id in overrides:
            raise ContractError(f"taxonomy duplicates problem override {problem_id}")
        overrides[problem_id] = knowledge_ids
    point_ids = {point["id"] for point in _require_list(taxonomy.get("knowledgePoints"), "taxonomy.knowledgePoints")}
    if any(knowledge_id not in point_ids for values in overrides.values() for knowledge_id in values):
        raise ContractError("taxonomy problem override references an unknown knowledge point")
    legacy_by_problem = {problem["problemId"]: problem for problem in legacy["problems"]}
    if set(legacy_by_problem) != {problem["problemId"] for problem in derived["problems"]}:
        raise ContractError("legacy and current snapshot problem identities differ")
    for problem in derived["problems"]:
        legacy_problem = legacy_by_problem[problem["problemId"]]
        if legacy_problem.get("title") != problem["title"] or float(legacy_problem.get("maxScore")) != float(problem["maxScore"]):
            raise ContractError(f"legacy and current snapshot facts differ for problem {problem['problemId']}")
        if legacy_problem.get("submissionCount") != problem["metrics"]["submissionCount"] or legacy_problem.get("acceptedSubmissionCount") != problem["metrics"]["acceptedSubmissionCount"] or legacy_problem.get("attemptingActorCount") != problem["metrics"]["attemptingActorCount"] or legacy_problem.get("acceptedActorCount") != problem["metrics"]["acceptedActorCount"]:
            raise ContractError(f"legacy and current snapshot metrics differ for problem {problem['problemId']}")
        tags = legacy_problem.get("sourceTags")
        if not isinstance(tags, list) or any(tag not in mappings for tag in tags):
            raise ContractError(f"legacy source tag mapping is incomplete for problem {problem['problemId']}")
        if tags and problem["problemId"] in overrides:
            raise ContractError(f"problem {problem['problemId']} has both curated tags and a manual override")
        if tags:
            problem["knowledgePointIds"] = sorted(mappings[tag] for tag in tags)
        elif problem["problemId"] in overrides:
            problem["knowledgePointIds"] = overrides[problem["problemId"]]
        else:
            raise ContractError(f"problem {problem['problemId']} lacks an explicit knowledge assignment")
    if set(overrides) != {
        problem["problemId"] for problem in derived["problems"] if not legacy_by_problem[problem["problemId"]]["sourceTags"]
    }:
        raise ContractError("taxonomy problem overrides do not exactly cover untagged legacy problems")


def prepare_dataset(
    *,
    snapshot_path: Path,
    snapshot_sha256: str,
    legacy_path: Path,
    taxonomy_path: Path,
    output: Path,
) -> dict[str, Any]:
    snapshot_raw = snapshot_path.read_bytes()
    actual_snapshot_sha256 = sha256_bytes(snapshot_raw)
    if actual_snapshot_sha256 != snapshot_sha256:
        raise ContractError(
            f"snapshot SHA-256 {actual_snapshot_sha256} differs from required {snapshot_sha256}"
        )
    snapshot = load_json_strict(snapshot_path)
    legacy_raw = legacy_path.read_bytes()
    legacy = load_json_strict(legacy_path)
    if canonical_bytes(legacy) != legacy_raw:
        raise ContractError("legacy extract bytes are not canonical")
    taxonomy_raw = taxonomy_path.read_bytes()
    taxonomy = load_json_strict(taxonomy_path)
    if taxonomy.get("schema") != "ascendany.recommendation.legacy-tag-taxonomy.v1":
        raise ContractError("taxonomy schema is invalid")
    derived = _derive_snapshot(_require_object(snapshot, "snapshot"))
    _bind_legacy(derived, _require_object(legacy, "legacy extract"), _require_object(taxonomy, "taxonomy"))
    document = {
        "schema": DATASET_SCHEMA,
        "source": {
            "platform": "pintia",
            "problemSetId": snapshot["exam"]["problemSetId"],
            "snapshotSchema": snapshot["schema"],
            "snapshotSha256": actual_snapshot_sha256,
            "snapshotExporter": snapshot["exporter"],
            "legacyExtractSha256": sha256_bytes(legacy_raw),
            "taxonomySha256": sha256_bytes(taxonomy_raw),
        },
        "analytics": {
            "algorithmVersion": "ascendany_analytics_v1",
            "acceptedVerdicts": [ACCEPTED_VERDICT],
            "winsor": {"low": 0.05, "high": 0.95},
            "rating": {
                "initial": 800,
                "binarySearchMin": -2000,
                "binarySearchMax": 8000,
                "binarySearchSteps": 30,
            },
            "freshDatabaseSnapshotCount": 1,
        },
        **derived,
    }
    raw = canonical_bytes(document)
    write_immutable(output, raw)
    return {"path": str(output.resolve()), "sha256": sha256_bytes(raw), "document": document}
