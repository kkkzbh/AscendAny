from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .canonical import ContractError
from .catalog import build_catalog
from .dataset import prepare_dataset
from .extract import extract_legacy


def _path(value: str) -> Path:
    return Path(value).expanduser()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ascendany-recommendation-trainer")
    commands = parser.add_subparsers(dest="command", required=True)

    extract = commands.add_parser("extract-legacy", help="read a de-identified legacy set extract from km6")
    extract.add_argument("--output", type=_path, required=True)
    extract.add_argument("--extracted-at", required=True)
    extract.add_argument("--problem-set-id", default="2039341868571590656")
    extract.add_argument("--host", default="km6")
    extract.add_argument("--container", default="ascendany-postgres")

    prepare = commands.add_parser("prepare-dataset", help="derive current v2 features without retaining PII or code")
    prepare.add_argument("--snapshot", type=_path, required=True)
    prepare.add_argument("--snapshot-sha256", required=True)
    prepare.add_argument("--legacy", type=_path, required=True)
    prepare.add_argument("--taxonomy", type=_path, required=True)
    prepare.add_argument("--output", type=_path, required=True)

    catalog = commands.add_parser("build-catalog", help="emit the exact current knowledge-catalog candidate")
    catalog.add_argument("--dataset", type=_path, required=True)
    catalog.add_argument("--taxonomy", type=_path, required=True)
    catalog.add_argument("--output", type=_path, required=True)

    train_parser = commands.add_parser("train", help="fit and emit a production inference-model artifact")
    train_parser.add_argument("--project-root", type=_path, required=True)
    train_parser.add_argument("--dataset", type=_path, required=True)
    train_parser.add_argument("--catalog", type=_path, required=True)
    train_parser.add_argument("--feature-schema", type=_path, required=True)
    train_parser.add_argument("--output-dir", type=_path, required=True)
    train_parser.add_argument("--trained-at", required=True)

    verify = commands.add_parser("verify-go", help="run authoritative Go snapshot/model/catalog gates")
    verify.add_argument("--project-root", type=_path, required=True)
    verify.add_argument("--ascendany-repo", type=_path, required=True)
    verify.add_argument("--snapshot", type=_path, required=True)
    verify.add_argument("--run-dir", type=_path, required=True)
    return parser


def _run(arguments: argparse.Namespace) -> dict[str, Any]:
    if arguments.command == "extract-legacy":
        result = extract_legacy(
            output=arguments.output,
            extracted_at=arguments.extracted_at,
            problem_set_id=arguments.problem_set_id,
            host=arguments.host,
            container=arguments.container,
        )
    elif arguments.command == "prepare-dataset":
        result = prepare_dataset(
            snapshot_path=arguments.snapshot,
            snapshot_sha256=arguments.snapshot_sha256,
            legacy_path=arguments.legacy,
            taxonomy_path=arguments.taxonomy,
            output=arguments.output,
        )
    elif arguments.command == "build-catalog":
        result = build_catalog(
            dataset_path=arguments.dataset,
            taxonomy_path=arguments.taxonomy,
            output=arguments.output,
        )
    elif arguments.command == "train":
        from .training import train

        result = train(
            project_root=arguments.project_root,
            dataset_path=arguments.dataset,
            catalog_path=arguments.catalog,
            feature_schema_path=arguments.feature_schema,
            output_dir=arguments.output_dir,
            trained_at=arguments.trained_at,
        )
    elif arguments.command == "verify-go":
        from .verification import verify_with_go

        result = verify_with_go(
            project_root=arguments.project_root,
            ascendany_repo=arguments.ascendany_repo,
            snapshot_path=arguments.snapshot,
            run_dir=arguments.run_dir,
        )
    else:
        raise AssertionError(f"unhandled command {arguments.command}")
    result.pop("document", None)
    return result


def main() -> None:
    parser = _parser()
    try:
        result = _run(parser.parse_args())
    except ContractError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from error
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()

