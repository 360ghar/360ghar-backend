# Procfile

# Bind to the platform-provided PORT using the robust run.py script
web: python run.py

# Tour job worker (ai_jobs queue). A separate service from the same image.
# Railway setup steps: docs/tours-v2.md.
worker: python -m app.worker
