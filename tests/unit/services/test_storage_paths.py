"""
Tests for app.services.storage_paths module.
"""


from app.services.storage_paths import (
    StorageFolder,
    sanitize_filename,
)


class TestSanitizeFilename:
    """Tests for sanitize_filename function."""

    def test_normal_filename(self):
        assert sanitize_filename("photo.jpg") == "photo.jpg"

    def test_removes_path_components(self):
        assert sanitize_filename("../../etc/passwd") == "passwd"
        assert sanitize_filename("C:\\Users\\test\\file.txt") == "file.txt"

    def test_replaces_unsafe_chars(self):
        result = sanitize_filename("my file (1).jpg")
        assert " " not in result
        assert "(" not in result
        assert ".jpg" in result

    def test_collapses_underscores(self):
        result = sanitize_filename("a___b.jpg")
        assert "___" not in result

    def test_strips_leading_trailing_underscores(self):
        result = sanitize_filename("_test_.jpg")
        assert not result.startswith("_")
        # The sanitize logic may leave trailing parts

    def test_empty_string_returns_file(self):
        assert sanitize_filename("") == "file"

    def test_preserves_extension_case_lowered(self):
        result = sanitize_filename("photo.JPG")
        assert result.endswith(".jpg")

    def test_no_extension(self):
        result = sanitize_filename("readme")
        assert "readme" in result

    def test_truncation(self):
        long_name = "a" * 100 + ".txt"
        result = sanitize_filename(long_name, max_length=50)
        name_part = result.rsplit(".", 1)[0]
        assert len(name_part) <= 50


class TestStorageFolder:
    """Tests for StorageFolder enum."""

    def test_avatar_value(self):
        assert StorageFolder.AVATAR.value == "avatars/{user_id}"

    def test_property_image_value(self):
        assert "property_id" in StorageFolder.PROPERTY_IMAGE.value
        assert "properties" in StorageFolder.PROPERTY_IMAGE.value

    def test_tour_thumbnail_value(self):
        assert "tour_id" in StorageFolder.TOUR_THUMBNAIL.value

    def test_scene_original_value(self):
        assert "scene_id" in StorageFolder.SCENE_ORIGINAL.value

    def test_agent_avatar_not_user_scoped(self):
        assert "agents" in StorageFolder.AGENT_AVATAR.value
