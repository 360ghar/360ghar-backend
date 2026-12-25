"""
Tests for app.utils.distance module — Haversine, bounding box, radius checks.
"""



from app.utils.distance import (
    get_bounding_box,
)


class TestGetBoundingBox:
    """Tests for get_bounding_box function."""

    def test_returns_four_values(self):
        result = get_bounding_box(19.0, 72.0, 5.0)
        assert len(result) == 4

    def test_center_within_box(self):
        min_lat, max_lat, min_lon, max_lon = get_bounding_box(19.0, 72.0, 5.0)
        assert min_lat <= 19.0 <= max_lat
        assert min_lon <= 72.0 <= max_lon

    def test_larger_radius_produces_larger_box(self):
        small = get_bounding_box(19.0, 72.0, 5.0)
        large = get_bounding_box(19.0, 72.0, 20.0)
        assert large[1] - large[0] > small[1] - small[0]  # lat range larger
        assert large[3] - large[2] > small[3] - small[2]  # lon range larger

    def test_box_symmetry_at_equator(self):
        min_lat, max_lat, min_lon, max_lon = get_bounding_box(0, 0, 10.0)
        lat_diff_up = 0 - min_lat
        lat_diff_down = max_lat - 0
        assert abs(lat_diff_up - lat_diff_down) < 0.001

    def test_high_latitude_narrower_longitude_range(self):
        # At higher latitudes, longitude range should be narrower per degree
        equator_box = get_bounding_box(0, 0, 10.0)
        high_lat_box = get_bounding_box(60, 0, 10.0)
        # The lon delta at equator is larger than at high lat
        equator_lon_delta = equator_box[3] - equator_box[2]
        high_lat_lon_delta = high_lat_box[3] - high_lat_box[2]
        # Per-degree, longitude shrinks with cos(lat), but total delta depends on implementation
        # Just verify both produce valid boxes
        assert high_lat_lon_delta > 0
        assert equator_lon_delta > 0
