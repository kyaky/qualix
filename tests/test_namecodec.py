"""Test vectors for the legacy key-887 character-shift codec."""

import pytest

from qualix.namecodec import decode_char, decode_text, encode_char, encode_text


VECTORS = [
    ("\u0000", "\u0377"),
    ("\u0001", "\u0378"),
    ("\u0020", "\u0397"),
    ("\u0041", "\u03b8"),  # A -> θ
    ("\u007f", "\u03f6"),
    ("\u07ff", "\u0b76"),
    ("\u0800", "\u0b77"),
    ("\ud7fe", "\ue375"),
    ("\ud7ff", "\ue376"),
    ("\ue000", "\ue377"),
    ("\ue001", "\ue378"),
    ("\ufffd", "\u0374"),
    ("\ud4b8", "\ue02f"),  # +887 lands in the surrogate block -> +0x800
    ("\uf8b8", "\ufc2f"),
]


@pytest.mark.parametrize("plain,encoded", VECTORS)
def test_encode_decode_vectors(plain, encoded):
    assert encode_char(plain) == encoded
    assert decode_char(encoded) == plain


def test_real_sample_name():
    assert decode_text("θϞϩϠϚϬϣϫϬϩϜ") == "Agriculture"
    assert encode_text("Agriculture") == "θϞϩϠϚϬϣϫϬϩϜ"
    assert decode_text("ϟϫϫϧαΦΦϮϮϮΥϮϘϣϢϠϥϞΤϝϠϪϟΥϦϩϞΦϘϙϦϬϫΥϧϟϧ") == (
        "http://www.walking-fish.org/about.php"
    )


def test_other_key():
    # key 3, probed: U+0041 -> U+0044, U+D7FF -> U+E002
    assert encode_char("\u0041", 3) == "\u0044"
    assert encode_char("\ud7ff", 3) == "\ue002"
    assert decode_char("\ue002", 3) == "\ud7ff"
    with pytest.raises(ValueError):
        encode_char("A", 2)
    with pytest.raises(ValueError):
        encode_char("A", 2048)


def test_invalid_characters_are_rejected():
    for bad in ("\ud800", "\udfff", "\ufffe", "\uffff"):
        with pytest.raises(ValueError):
            encode_char(bad)
