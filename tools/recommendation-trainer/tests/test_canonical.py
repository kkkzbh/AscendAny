from __future__ import annotations

import hashlib
from decimal import Decimal
from pathlib import Path

import pytest

from ascendany_recommendation_trainer.canonical import (
    ContractError,
    canonical_bytes,
    loads_json_strict,
    write_immutable,
)


def test_ascendany_canonicalization_vector() -> None:
    source = b' {"z":2.0,"a":1e0,"nested":{"b":-0}} '
    parsed = loads_json_strict(source, "contract vector")
    canonical = canonical_bytes(parsed)
    assert canonical == b'{"a":1,"nested":{"b":0},"z":2}'
    assert hashlib.sha256(canonical).hexdigest() == "55341ef961161600afa39e81af7b00536bfde4870e20595a4256ffce6ce25e35"


def test_canonical_numbers_expand_exponents_and_normalize_negative_zero() -> None:
    assert canonical_bytes([Decimal("1e-8"), Decimal("-0.000"), Decimal("12.3400")]) == b"[0.00000001,0,12.34]"


def test_duplicate_keys_are_rejected() -> None:
    with pytest.raises(ContractError, match="duplicate JSON key"):
        loads_json_strict(b'{"a":1,"a":2}')


def test_immutable_writer_accepts_only_identical_bytes(tmp_path: Path) -> None:
    path = tmp_path / "artifact.json"
    write_immutable(path, b"{}")
    write_immutable(path, b"{}")
    assert path.stat().st_mode & 0o777 == 0o644
    assert path.stat().st_nlink == 1
    with pytest.raises(ContractError, match="different bytes"):
        write_immutable(path, b"[]")

