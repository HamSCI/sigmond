"""sigmond keeps its own table of encoding names, because the TUI must not
need ka9q-python.  It has to read every name as radiod does (src/rtp.c)."""
import pytest

from sigmond.ka9q_encoding import decode_encoding, encoding_to_int

RADIOD = {
    "s16be": 2, "s16": 2, "int": 2, "s16le": 1,
    "f32": 4, "float": 4, "f32le": 4, "f32be": 8,
    "f16": 6, "f16le": 6, "f16be": 9,
    "opus": 3, "opus-voip": 7, "ax25": 5, "ax.25": 5,
    "ulaw": 10, "mulaw": 10, "pcmu": 10, "alaw": 11, "pcma": 11,
}


@pytest.mark.parametrize("name", sorted(RADIOD))
def test_every_radiod_name(name):
    assert encoding_to_int(name) == RADIOD[name]


def test_every_number_has_a_name_that_reads_back():
    for number in set(RADIOD.values()):
        assert encoding_to_int(decode_encoding(number)) == number


def test_the_table_matches_ka9q_python():
    parse_encoding = getattr(pytest.importorskip("ka9q"), "parse_encoding", None)
    if parse_encoding is None:
        pytest.skip("this ka9q-python predates parse_encoding")
    assert {n: parse_encoding(n) for n in RADIOD} == RADIOD
