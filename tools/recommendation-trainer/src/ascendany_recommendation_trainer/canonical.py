from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


class ContractError(ValueError):
    """Raised when input or output violates an explicit trainer contract."""


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContractError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def load_json_strict(path: Path) -> Any:
    raw = path.read_bytes()
    return loads_json_strict(raw, str(path))


def loads_json_strict(raw: bytes, label: str = "JSON input") -> Any:
    try:
        text = raw.decode("utf-8", errors="strict")
        decoder = json.JSONDecoder(
            parse_float=Decimal,
            parse_int=int,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ContractError(f"non-finite JSON number: {value}")
            ),
            object_pairs_hook=_reject_duplicate_pairs,
        )
        start = len(text) - len(text.lstrip())
        value, end = decoder.raw_decode(text, start)
    except (UnicodeDecodeError, json.JSONDecodeError, ContractError) as error:
        raise ContractError(f"invalid JSON in {label}: {error}") from error
    if text[end:].strip():
        raise ContractError(f"trailing JSON value in {label}")
    return value


def _string(value: str) -> str:
    if "\x00" in value:
        raise ContractError("NUL is forbidden in canonical JSON strings")
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        encoded.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _number(value: int | float | Decimal) -> str:
    if isinstance(value, bool):
        raise ContractError("boolean reached numeric canonicalizer")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ContractError("canonical JSON numbers must be finite")
        value = Decimal(repr(value))
    if not value.is_finite():
        raise ContractError("canonical JSON numbers must be finite")
    if value.is_zero():
        return "0"
    try:
        rendered = format(value, "f")
    except InvalidOperation as error:
        raise ContractError("JSON number cannot be rendered canonically") from error
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    if rendered == "-0":
        return "0"
    return rendered


def canonical_bytes(value: Any) -> bytes:
    def encode(item: Any, depth: int) -> str:
        if depth > 64:
            raise ContractError("canonical JSON nesting exceeds 64 levels")
        if item is None:
            return "null"
        if item is True:
            return "true"
        if item is False:
            return "false"
        if isinstance(item, str):
            return _string(item)
        if isinstance(item, (int, float, Decimal)):
            return _number(item)
        if isinstance(item, list):
            return "[" + ",".join(encode(value, depth + 1) for value in item) + "]"
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                raise ContractError("canonical JSON object keys must be strings")
            return "{" + ",".join(
                f"{_string(key)}:{encode(item[key], depth + 1)}" for key in sorted(item)
            ) + "}"
        raise ContractError(f"unsupported canonical JSON type: {type(item).__name__}")

    return encode(value, 0).encode("utf-8")


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical_digest(value: Any) -> str:
    return sha256_bytes(canonical_bytes(value))


def write_immutable(path: Path, raw: bytes, mode: int = 0o644) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        existing = path.read_bytes()
        if existing != raw:
            raise ContractError(f"immutable output already exists with different bytes: {path}")
        if path.stat().st_mode & 0o777 != mode:
            raise ContractError(f"immutable output has unexpected mode: {path}")
        return
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary.exists():
            temporary.unlink()
