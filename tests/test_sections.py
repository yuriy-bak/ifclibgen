"""Duct sections rule."""

import pytest

from ifclibgen.sections import split, split_text


@pytest.mark.parametrize("length,expected", [
    (1900, (1, [700], False)),          # 1200 + 700
    (2400, (2, [], False)),             # whole pieces
    (3900, (3, [300], False)),          # rest above the minimum
    (2500, (1, [700, 600], False)),     # rest 100 < 200: 1200 + 100 -> 700 (up to 100 mm) + 600
    (1250, (0, [700, 550], False)),
    (150, (0, [150], True)),            # shorter than the minimum: check
])
def test_split_rect(length, expected):
    n, inserts, check = split(length, 1200, 200)
    assert (n, [round(i, 3) for i in inserts], check) == expected


def test_split_round_and_text():
    n, inserts, _ = split(6100, 3000, 200)
    assert (n, inserts) == (1, [1600, 1500])
    assert split_text(n, inserts, 3000) == "1 × 3000 + 1600 + 1500"
