"""The X-Tours-GPU-Signature header and the shared signing vector."""

from __future__ import annotations

import pytest

from tests.conftest import load_golden
from tours360_gpu.signing import parse_signature_header, sign_body, verify_signature


def test_signing_vector():
    vector = load_golden("signing-vector.json")
    body = vector["body"].encode()

    header = sign_body(vector["secret"], body, timestamp=vector["t"])

    assert header == vector["expected"]
    assert verify_signature(vector["secret"], body, vector["expected"], now=vector["t"])


def test_verify_accepts_the_tolerance_and_rejects_stale():
    header = sign_body("s3cret", b"{}", timestamp=1000)
    assert verify_signature("s3cret", b"{}", header, now=1300)
    assert verify_signature("s3cret", b"{}", header, now=700)
    assert not verify_signature("s3cret", b"{}", header, now=1301)
    assert not verify_signature("s3cret", b"{}", header, now=699)


def test_verify_rejects_tampered_body_and_wrong_secret():
    header = sign_body("s3cret", b'{"a":1}', timestamp=1000)
    assert not verify_signature("s3cret", b'{"a":2}', header, now=1000)
    assert not verify_signature("other", b'{"a":1}', header, now=1000)
    assert not verify_signature("", b'{"a":1}', header, now=1000)


@pytest.mark.parametrize(
    "header", [None, "", "garbage", "t=abc,v1=00", "v1=00", "t=1000", "t=1000,v1="]
)
def test_verify_rejects_malformed_headers(header):
    assert not verify_signature("s3cret", b"{}", header, now=1000)


def test_any_matching_v1_is_accepted():
    good = sign_body("s3cret", b"{}", timestamp=1000).split(",v1=")[1]
    assert verify_signature("s3cret", b"{}", f"t=1000, v1=deadbeef, v1={good}", now=1000)
    assert parse_signature_header("t=5,v1=a,v1=b") == (5, ["a", "b"])


def test_sign_needs_a_secret():
    with pytest.raises(ValueError):
        sign_body("", b"{}", timestamp=1)


@pytest.mark.parametrize(
    "header",
    [
        "t=1000,v1=\u00e9\u00e9",  # non-ASCII v1: compare_digest would raise TypeError
        "t=\u00b2,v1=00",  # a digit for str.isdigit(), not for int()
        "t=" + "9" * 5000 + ",v1=00",  # past int()'s digit limit
        "t=1000,v1=ZZ",
    ],
    ids=["non_ascii_v1", "non_ascii_digit_t", "huge_t", "non_hex_v1"],
)
def test_malformed_header_parts_are_refused_without_an_error(header):
    assert not verify_signature("s3cret", b"{}", header, now=1000)
