"""
Tests for app.utils.validators module — ValidationUtils.
"""

import re

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from app.core.exceptions import ValidationException
from app.schemas.lead import normalize_mobile
from app.utils.validators import ValidationUtils


class TestSanitizeString:
    """Tests for sanitize_string."""

    def test_strip_whitespace(self):
        assert ValidationUtils.sanitize_string("  hello  ") == "hello"

    def test_html_stripping(self):
        # HTML tags are stripped entirely (more secure than entity escaping,
        # and preserves the plain-text content).
        result = ValidationUtils.sanitize_string("<script>alert('xss')</script>")
        assert "<script>" not in result
        assert "&lt;script&gt;" not in result
        assert result == "alert('xss')"

    def test_preserves_apostrophes(self):
        # Regression: html.escape() previously turned "O'Brien" into "O&#x27;Brien".
        # bleach.clean strips tags but leaves the apostrophe intact.
        result = ValidationUtils.sanitize_string("O'Brien")
        assert "'" in result
        assert result == "O'Brien"

    def test_max_length_truncation(self):
        long_str = "a" * 300
        result = ValidationUtils.sanitize_string(long_str, max_length=255)
        assert len(result) == 255

    def test_empty_string(self):
        assert ValidationUtils.sanitize_string("") == ""

    def test_none_passthrough(self):
        assert ValidationUtils.sanitize_string(None) is None


class TestSanitizeHtml:
    """Tests for sanitize_html."""

    def test_allows_safe_tags(self):
        html = "<p>Hello <strong>World</strong></p>"
        result = ValidationUtils.sanitize_html(html)
        assert "<p>" in result
        assert "<strong>" in result

    def test_strips_dangerous_tags(self):
        html = "<script>alert('xss')</script><p>Safe</p>"
        result = ValidationUtils.sanitize_html(html)
        assert "<script>" not in result
        assert "<p>" in result

    def test_empty_string(self):
        assert ValidationUtils.sanitize_html("") == ""

    def test_none_passthrough(self):
        assert ValidationUtils.sanitize_html(None) is None


class TestValidatePhone:
    """Tests for validate_phone — E.164 phone number validation."""

    def test_valid_e164(self):
        assert ValidationUtils.validate_phone("+919876543210") == "+919876543210"

    def test_10_digit_india_assumed(self):
        result = ValidationUtils.validate_phone("9876543210")
        assert result == "+919876543210"

    def test_international_without_plus(self):
        result = ValidationUtils.validate_phone("919876543210")
        assert result.startswith("+")

    def test_00_prefix_converted_to_plus(self):
        result = ValidationUtils.validate_phone("0091976543210")
        assert result.startswith("+")

    def test_strips_spaces_dashes(self):
        result = ValidationUtils.validate_phone("+91 987-654-3210")
        assert " " not in result
        assert "-" not in result

    def test_invalid_phone_raises(self):
        with pytest.raises(ValidationException, match="Invalid phone"):
            ValidationUtils.validate_phone("abc")

    def test_empty_returns_empty(self):
        assert ValidationUtils.validate_phone("") == ""

    def test_none_returns_none(self):
        assert ValidationUtils.validate_phone(None) is None


class TestValidatePincode:
    """Tests for validate_pincode."""

    def test_valid_6_digit(self):
        assert ValidationUtils.validate_pincode("400001") == "400001"

    def test_strips_whitespace(self):
        assert ValidationUtils.validate_pincode("  400001  ") == "400001"

    def test_invalid_length_rejected(self):
        with pytest.raises(ValidationException, match="pincode"):
            ValidationUtils.validate_pincode("12345")

    def test_non_digit_rejected(self):
        with pytest.raises(ValidationException, match="pincode"):
            ValidationUtils.validate_pincode("ABCDEF")

    def test_none_returns_none(self):
        assert ValidationUtils.validate_pincode(None) is None

    def test_empty_returns_empty(self):
        assert ValidationUtils.validate_pincode("") == ""


class TestValidateListInput:
    """Tests for validate_list_input."""

    def test_valid_list(self):
        items = ["a", "b", "c"]
        assert ValidationUtils.validate_list_input(items) == items

    def test_exceeds_max_items(self):
        with pytest.raises(ValidationException, match="100"):
            ValidationUtils.validate_list_input(list(range(101)))

    def test_invalid_values_rejected(self):
        with pytest.raises(ValidationException, match="Invalid"):
            ValidationUtils.validate_list_input(
                ["a", "b", "c"],
                allowed_values=["a", "b"],
            )

    def test_all_values_allowed(self):
        items = ["a", "b"]
        assert ValidationUtils.validate_list_input(items, allowed_values=["a", "b", "c"]) == items


class TestIsAbsoluteUrl:
    """Tests for is_absolute_url.

    Locks in the behaviour that identifies (but does NOT reachability-check)
    absolute URLs. The historical hc_properties phantom URL passes this
    scheme check; reachability is validated separately by
    verify_image_urls_async (see test_url_verification.py).
    """

    def test_https_is_absolute(self):
        assert ValidationUtils.is_absolute_url("https://example.com/x.jpg") is True

    def test_http_is_absolute(self):
        assert ValidationUtils.is_absolute_url("http://example.com/x.jpg") is True

    def test_relative_path_is_not_absolute(self):
        assert ValidationUtils.is_absolute_url("hc_properties/x/listing_images/y.webp") is False

    def test_protocol_relative_is_not_absolute(self):
        # "//example.com/x" lacks a scheme; only http/https count here.
        assert ValidationUtils.is_absolute_url("//example.com/x.jpg") is False

    def test_empty_and_none(self):
        assert ValidationUtils.is_absolute_url("") is False
        assert ValidationUtils.is_absolute_url(None) is False  # type: ignore[arg-type]

    def test_phantom_hc_properties_url_is_absolute(self):
        """Regression anchor: the phantom URL passes scheme validation.

        This confirms why the reachability layer (verify_image_urls_async)
        is required in addition to this check.
        """
        phantom = (
            "https://res.cloudinary.com/ddbhzlzy1/image/upload/360ghar/"
            "hc_properties/00171-ompee-drona-floors-palam-vihar-3bhk-builder-floor/"
            "listing_images/master_bedroom.webp"
        )
        assert ValidationUtils.is_absolute_url(phantom) is True

    def test_working_cloudinary_url_is_absolute(self):
        working = (
            "https://res.cloudinary.com/ddbhzlzy1/image/upload/v1781553648/"
            "360ghar/properties/1531/entrance.webp"
        )
        assert ValidationUtils.is_absolute_url(working) is True


PHONE_TEXT = st.text(alphabet=st.characters(categories=["Nd", "No"]) | st.sampled_from("+-() 0179"))


@given(raw=PHONE_TEXT)
@example(raw="9८७६५४३२१०")
@example(raw="987654321²")
def test_an_accepted_phone_is_e164_in_ascii_digits(raw: str) -> None:
    """str.isdigit() and \\d also take Hindi digits. A number stored in them matches no login."""
    try:
        phone = ValidationUtils.validate_phone(raw)
    except ValidationException:
        return
    assert not phone or re.fullmatch(r"\+?[1-9][0-9]{1,14}", phone)


@given(raw=PHONE_TEXT)
@example(raw="9८७६५४३२१०")
def test_an_accepted_lead_mobile_is_ten_ascii_digits(raw: str) -> None:
    try:
        phone = normalize_mobile(raw)
    except ValueError:
        return
    assert re.fullmatch(r"[6-9][0-9]{9}", phone)
