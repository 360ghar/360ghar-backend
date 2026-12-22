"""Tours GPU worker: runs ``tours360.gpu-job/1`` jobs and reports ``tours360.gpu-event/1`` events.

- ``contract``: the job and event models and the job limits.
- ``signing``: the ``X-Tours-GPU-Signature`` HMAC header.
- ``handlers``: one slot for each GPU job type.
- ``runner``: runs a job and sends its events to the API.
- ``cli``: ``python -m tours360_gpu run <job.json>``.
"""

from __future__ import annotations

__version__ = "0.1.0"
