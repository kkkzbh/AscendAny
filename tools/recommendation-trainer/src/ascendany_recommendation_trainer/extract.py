from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from .canonical import (
    ContractError,
    canonical_bytes,
    loads_json_strict,
    sha256_bytes,
    write_immutable,
)


LEGACY_EXTRACT_SCHEMA = "ascendany.recommendation.legacy-extract.v1"
SAFE_REMOTE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
PINTIA_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def legacy_query(problem_set_id: str) -> str:
    if not PINTIA_ID.fullmatch(problem_set_id):
        raise ContractError("problem set ID is outside the Pintia identity domain")
    return f"""
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
WITH target_exams AS (
    SELECT DISTINCT e.exam_id, e.title, e.starts_at, e.ends_at
    FROM ascendany.exams AS e
    JOIN ascendany.exam_problem_external_links AS link ON link.exam_id = e.exam_id
    WHERE link.source_platform = 'pintia'
      AND link.problem_set_id = '{problem_set_id}'
),
selected_exam AS (
    SELECT min(exam_id) AS exam_id FROM target_exams
),
exam_fingerprints AS (
    SELECT target.exam_id,
           (SELECT count(*) FROM ascendany.exam_problems p WHERE p.exam_id = target.exam_id) AS problem_count,
           (SELECT count(*) FROM ascendany.exam_participants p WHERE p.exam_id = target.exam_id) AS participant_count,
           (SELECT count(*) FROM ascendany.submissions s WHERE s.exam_id = target.exam_id) AS submission_count,
           (SELECT md5(string_agg(s.row_hash, ',' ORDER BY s.row_hash))
              FROM ascendany.submissions s WHERE s.exam_id = target.exam_id) AS submission_fingerprint_md5,
           (SELECT md5(string_agg(
                    p.problem_code || ':' || coalesce(link.content_sha256, '') || ':' || coalesce(p.points::text, ''),
                    ',' ORDER BY p.problem_code))
              FROM ascendany.exam_problems p
              LEFT JOIN ascendany.exam_problem_external_links link
                ON link.exam_id = p.exam_id AND link.exam_problem_id = p.exam_problem_id
             WHERE p.exam_id = target.exam_id) AS problem_fingerprint_md5,
           (SELECT md5(string_agg(
                    p.student_id::text || ':' || p.absent::text || ':' || coalesce(p.total_score::text, ''),
                    ',' ORDER BY p.student_id))
              FROM ascendany.exam_participants p WHERE p.exam_id = target.exam_id) AS participant_fingerprint_md5
    FROM target_exams target
),
problem_rows AS (
    SELECT link.external_problem_id AS problem_id,
           min(problem.problem_title) AS title,
           min(problem.points) AS max_score,
           count(submission.submission_id) AS submission_count,
           count(submission.submission_id) FILTER (WHERE submission.verdict = '答案正确') AS accepted_submission_count,
           count(DISTINCT submission.student_id) AS attempting_actor_count,
           count(DISTINCT submission.student_id) FILTER (WHERE submission.verdict = '答案正确') AS accepted_actor_count,
           coalesce((
               SELECT jsonb_agg(tag.knowledge_point ORDER BY tag.knowledge_point)
               FROM (
                   SELECT DISTINCT external_tag.knowledge_point
                   FROM ascendany.external_problem_tags external_tag
                   WHERE external_tag.source_platform = link.source_platform
                     AND external_tag.external_problem_id = link.external_problem_id
               ) tag
           ), '[]'::jsonb) AS source_tags
    FROM selected_exam selected
    JOIN ascendany.exam_problem_external_links link ON link.exam_id = selected.exam_id
    JOIN ascendany.exam_problems problem
      ON problem.exam_id = link.exam_id AND problem.exam_problem_id = link.exam_problem_id
    LEFT JOIN ascendany.submissions submission
      ON submission.exam_id = problem.exam_id AND submission.problem_code = problem.problem_code
    GROUP BY link.external_problem_id, link.source_platform
),
actor_summary AS (
    SELECT count(*) AS actor_count,
           min(metrics.rating) AS rating_minimum,
           max(metrics.rating) AS rating_maximum,
           count(metrics.knowledge) AS knowledge_present_count,
           count(metrics.accuracy) AS accuracy_present_count,
           count(metrics.quality) AS quality_present_count,
           count(metrics.flexibility) AS flexibility_present_count,
           count(metrics.proficiency) AS proficiency_present_count
    FROM selected_exam selected
    JOIN ascendany.exam_participants participant ON participant.exam_id = selected.exam_id
    JOIN ascendany.student_current_metrics metrics ON metrics.student_id = participant.student_id
)
SELECT jsonb_build_object(
    'schema', '{LEGACY_EXTRACT_SCHEMA}',
    'database', 'AscendAny',
    'problemSetId', '{problem_set_id}',
    'selectedExamId', (SELECT exam_id FROM selected_exam),
    'examFingerprints', (
        SELECT jsonb_agg(jsonb_build_object(
            'examId', exam_id,
            'problemCount', problem_count,
            'participantCount', participant_count,
            'submissionCount', submission_count,
            'submissionFingerprintMd5', submission_fingerprint_md5,
            'problemFingerprintMd5', problem_fingerprint_md5,
            'participantFingerprintMd5', participant_fingerprint_md5
        ) ORDER BY exam_id) FROM exam_fingerprints
    ),
    'actorFeatureSummary', (
        SELECT jsonb_build_object(
            'actorCount', actor_count,
            'ratingMinimum', rating_minimum,
            'ratingMaximum', rating_maximum,
            'knowledgePresentCount', knowledge_present_count,
            'accuracyPresentCount', accuracy_present_count,
            'qualityPresentCount', quality_present_count,
            'flexibilityPresentCount', flexibility_present_count,
            'proficiencyPresentCount', proficiency_present_count
        ) FROM actor_summary
    ),
    'problems', (
        SELECT jsonb_agg(jsonb_build_object(
            'problemId', problem_id,
            'title', title,
            'maxScore', max_score,
            'submissionCount', submission_count,
            'acceptedSubmissionCount', accepted_submission_count,
            'attemptingActorCount', attempting_actor_count,
            'acceptedActorCount', accepted_actor_count,
            'sourceTags', source_tags
        ) ORDER BY problem_id) FROM problem_rows
    )
);
COMMIT;
""".lstrip()


def _validate_extract(document: Any) -> dict[str, Any]:
    if not isinstance(document, dict) or document.get("schema") != LEGACY_EXTRACT_SCHEMA:
        raise ContractError("legacy extraction returned an unexpected schema")
    fingerprints = document.get("examFingerprints")
    if not isinstance(fingerprints, list) or not fingerprints:
        raise ContractError("legacy extraction found no target exam")
    signature_fields = (
        "problemCount",
        "participantCount",
        "submissionCount",
        "submissionFingerprintMd5",
        "problemFingerprintMd5",
        "participantFingerprintMd5",
    )
    selected_signature = tuple(fingerprints[0].get(field) for field in signature_fields)
    if any(tuple(item.get(field) for field in signature_fields) != selected_signature for item in fingerprints):
        raise ContractError("legacy target exam rows are not exact duplicate imports")
    if selected_signature[:3] != (15, 35, 624):
        raise ContractError(
            f"legacy target set expected 15 problems, 35 participants, and 624 submissions; got {selected_signature[:3]}"
        )
    problems = document.get("problems")
    if not isinstance(problems, list) or len(problems) != 15:
        raise ContractError("legacy extraction did not return exactly 15 problems")
    problem_ids: set[str] = set()
    for problem in problems:
        if not isinstance(problem, dict) or not PINTIA_ID.fullmatch(str(problem.get("problemId", ""))):
            raise ContractError("legacy extraction contains an invalid problem identity")
        problem_id = str(problem["problemId"])
        if problem_id in problem_ids:
            raise ContractError(f"legacy extraction duplicates problem {problem_id}")
        problem_ids.add(problem_id)
        tags = problem.get("sourceTags")
        if not isinstance(tags, list) or not all(isinstance(tag, str) and tag for tag in tags) or len(tags) != len(set(tags)):
            raise ContractError(f"legacy problem {problem_id} has invalid source tags")
        problem["sourceTags"] = sorted(tags)
    return document


def extract_legacy(
    *,
    output: Path,
    extracted_at: str,
    problem_set_id: str,
    host: str = "km6",
    container: str = "ascendany-postgres",
) -> dict[str, Any]:
    if not SAFE_REMOTE_NAME.fullmatch(host) or not SAFE_REMOTE_NAME.fullmatch(container):
        raise ContractError("SSH host and PostgreSQL container names must be simple remote identities")
    query = legacy_query(problem_set_id)
    command = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "--",
        host,
        "podman",
        "exec",
        "-i",
        "-u",
        "postgres",
        container,
        "psql",
        "-X",
        "-q",
        "-A",
        "-t",
        "-U",
        "ascendany_cluster_admin",
        "-d",
        "AscendAny",
        "-v",
        "ON_ERROR_STOP=1",
    ]
    completed = subprocess.run(
        command,
        input=query.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        message = completed.stderr.decode("utf-8", errors="replace").strip()
        raise ContractError(f"read-only legacy extraction failed: {message}")
    document = _validate_extract(loads_json_strict(completed.stdout, "legacy PostgreSQL output"))
    document["extraction"] = {
        "host": host,
        "container": container,
        "transaction": "repeatable_read_read_only",
        "extractedAt": extracted_at,
        "querySha256": sha256_bytes(query.encode("utf-8")),
    }
    raw = canonical_bytes(document)
    write_immutable(output, raw)
    return {"path": str(output.resolve()), "sha256": sha256_bytes(raw), "document": document}
