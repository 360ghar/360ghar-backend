"""Application-wide size and dimension limits."""

MAX_STAGING_SOURCE_BYTES: int = 24 * 1024**2

# FCM token refresh buffer (seconds before actual expiry)
FCM_TOKEN_REFRESH_BUFFER_SECONDS: int = 300  # 5 minutes

# Largest PostgreSQL INTEGER (int4). Columns such as users.id, ai_jobs.user_id and
# tour_entitlements.user_id are INTEGER, so a larger id from a query or path
# parameter must give 422, not a database error.
PG_INT4_MAX: int = 2**31 - 1
