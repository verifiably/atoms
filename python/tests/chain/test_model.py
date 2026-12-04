import os
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from atoms.chain.errors import ChainStateInvalid
from atoms.chain.model import (
    ChainOutcome,
    Entry,
    GenesisEntry,
    IntentEntry,
    RegisteredEntry,
    SettledEntry,
    decode_entry,
    encode_entry,
    state_to_json,
)
from atoms.core.fingerprint import SymlinkState

_PREVIOUS = "a" * 64
_GENESIS = b'{"baseline":[],"class":"genesis","payload":"","previous":null}'


@pytest.mark.parametrize(
    ("previous", "entry"),
    [
        (None, GenesisEntry(b"opaque", (("a", (("kind", "absent"),)),))),
        (
            _PREVIOUS,
            RegisteredEntry(
                "tx_1",
                "sha256:" + "1" * 64,
                "consumer",
                (("a", (("kind", "absent"),)),),
                (("a", (("kind", "directory"), ("mode", "0o750"))),),
                None,
            ),
        ),
        (_PREVIOUS, SettledEntry("tx_1", "b" * 64, ChainOutcome.COMMITTED)),
        (_PREVIOUS, IntentEntry(b"opaque")),
    ],
    ids=("genesis", "registered", "settled", "intent"),
)
def test_decode_reuses_a_validated_envelope(previous: str | None, entry: Entry) -> None:
    encoded = encode_entry(previous, entry)

    decoded = decode_entry(encoded)

    assert decoded == (previous, entry)
    assert decode_entry(bytes(bytearray(encoded))) is decoded


@pytest.mark.parametrize(
    "malformed",
    [b" " + _GENESIS, _GENESIS[:-1]],
    ids=("noncanonical", "truncated"),
)
def test_decode_repeatedly_refuses_invalid_envelopes(malformed: bytes) -> None:
    decode_entry(_GENESIS)

    for _ in range(2):
        with pytest.raises(ChainStateInvalid):
            decode_entry(malformed)


def test_decode_refuses_non_exact_bytes_for_a_previously_decoded_envelope() -> None:
    class BytesSubclass(bytes):
        pass

    decode_entry(_GENESIS)

    for other in (bytearray(_GENESIS), memoryview(_GENESIS), BytesSubclass(_GENESIS)):
        with pytest.raises(ChainStateInvalid, match="chain envelope must be exact bytes"):
            decode_entry(cast(bytes, other))


def _envelope_of_size(length: int, letter: str = "x") -> bytes:
    def encode(target: str) -> bytes:
        return encode_entry(
            None, GenesisEntry(b"", (("fixture", state_to_json(SymlinkState(target, 0o777))),))
        )

    overhead = len(encode(letter)) - 1
    encoded = encode(letter * (length - overhead))
    assert len(encoded) == length
    return encoded


@pytest.mark.parametrize(
    ("length", "reuse"),
    [(65_536, True), (65_537, True), (524_288, True), (524_289, False)],
)
def test_large_decode_reuses_exact_bytes(length: int, reuse: bool) -> None:
    encoded = _envelope_of_size(length)

    first = decode_entry(encoded)
    second = decode_entry(bytes(bytearray(encoded)))

    assert second == first
    assert (second is first) is reuse


def test_decode_accepts_large_envelopes_without_retaining_them() -> None:
    entry = IntentEntry(b"x" * 512 * 1024)
    encoded = encode_entry(_PREVIOUS, entry)
    assert len(encoded) > 524_288

    first = decode_entry(encoded)
    second = decode_entry(encoded)

    assert first == second == (_PREVIOUS, entry)
    assert first is not second


def test_large_decode_eviction_is_separate_from_the_small_cache() -> None:
    small = decode_entry(_GENESIS)
    envelopes = [_envelope_of_size(65_538, letter) for letter in "abcde"]
    first, second, _, _ = [decode_entry(data) for data in envelopes[:4]]
    assert decode_entry(envelopes[0]) is first

    decode_entry(envelopes[4])

    assert decode_entry(envelopes[0]) is first
    redecoded = decode_entry(envelopes[1])
    assert redecoded == second
    assert redecoded is not second
    assert decode_entry(_GENESIS) is small


def test_large_cache_keeps_refusing_bad_bytes_after_a_successful_decode() -> None:
    envelope = _envelope_of_size(65_540)
    decoded = decode_entry(envelope)
    for _ in range(2):
        with pytest.raises(ChainStateInvalid, match="not canonical"):
            decode_entry(b" " + envelope)
        with pytest.raises(ChainStateInvalid, match="not valid UTF-8 JSON"):
            decode_entry(envelope[:-1])
        with pytest.raises(ChainStateInvalid, match="must be exact bytes"):
            decode_entry(cast(bytes, memoryview(envelope)))
    assert decode_entry(envelope) is decoded


def test_large_cache_starts_cold_in_a_fresh_process(tmp_path: Path) -> None:
    envelope = _envelope_of_size(65_550)
    warm = decode_entry(envelope)
    assert decode_entry(envelope) is warm
    completed = subprocess.run(
        [sys.executable, "-c", """
import sys
from atoms.chain import model

calls = []
decode_obj = model._decode_obj

def count(obj):
    calls.append(obj["class"])
    return decode_obj(obj)

model._decode_obj = count
data = sys.stdin.buffer.read()
first = model.decode_entry(data)
assert first[0] is None
assert calls == ["genesis"]
assert model.decode_entry(bytes(bytearray(data))) is first
assert calls == ["genesis"]
"""],
        input=envelope,
        env={
            "PATH": os.defpath,
            "HOME": str(tmp_path),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode()
