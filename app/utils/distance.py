import math


def get_bounding_box(lat: float, lon: float, radius_km: float) -> tuple[float, float, float, float]:
    """
    Get approximate bounding box coordinates for a given center point and radius.
    Useful for efficient database queries to pre-filter results before exact distance calculation.

    Args:
        lat, lon: Center point coordinates
        radius_km: Radius in kilometers

    Returns:
        Tuple of (min_lat, max_lat, min_lon, max_lon)
    """
    # Rough approximation: 1 degree of latitude ≈ 111 km
    # 1 degree of longitude ≈ 111 km * cos(latitude)
    lat_delta = radius_km / 111.0
    lon_delta = radius_km / (111.0 * math.cos(math.radians(lat)))

    return (
        lat - lat_delta,  # min_lat
        lat + lat_delta,  # max_lat
        lon - lon_delta,  # min_lon
        lon + lon_delta   # max_lon
    )
