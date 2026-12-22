"""Webhook endpoint packages (inbound integrations).

``router`` holds every webhook route: Supabase auth (``/webhooks/auth``) and
the GPU worker (``/webhooks/gpu``).
"""

from fastapi import APIRouter

from .auth import router as auth_router
from .gpu import router as gpu_router

router = APIRouter()
router.include_router(auth_router)
router.include_router(gpu_router)

__all__ = ["router"]
