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
)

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


def test_decode_accepts_large_envelopes_without_retaining_them() -> None:
    entry = IntentEntry(b"x" * 64 * 1024)
    encoded = encode_entry(_PREVIOUS, entry)

    first = decode_entry(encoded)
    second = decode_entry(encoded)

    assert first == second == (_PREVIOUS, entry)
    assert first is not second
