"""Verify an externally provisioned branded hostname. No provider writes."""

from __future__ import annotations

import asyncio
import re
import secrets

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.enums import TourVisibility
from app.models.tours import CustomDomain, Tour
from app.models.users import User
from app.services.custom_domain import _check_dns_txt_record, get_domain_by_hostname
from app.services.tour.publication import live


def _configured(hostname: str) -> bool:
    return bool(
        settings.TOUR_HOST_PROVIDER == "cloudflare"
        and re.fullmatch(r"[a-fA-F0-9]{32}", settings.TOUR_HOST_ZONE_ID)
        and re.fullmatch(r"[!-~]+", settings.TOUR_HOST_API_TOKEN)
        and re.fullmatch(r"[!-~]{32,256}", settings.TOUR_HOST_EDGE_SECRET)
        and len(hostname) <= 235
        and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", hostname)
        and hostname != "360ghar.com"
        and not hostname.endswith(".360ghar.com")
    )


async def certificate_active(hostname: str) -> bool:
    """Query a fixed read-only Cloudflare for SaaS endpoint. Never follow a redirect."""
    if not _configured(hostname):
        return False
    try:
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(timeout=4, follow_redirects=False, trust_env=False) as client,
        ):
            response = await client.get(
                f"https://api.cloudflare.com/client/v4/zones/{settings.TOUR_HOST_ZONE_ID}/custom_hostnames",
                params={"hostname": hostname},
                headers={"Authorization": f"Bearer {settings.TOUR_HOST_API_TOKEN}"},
            )
            if response.status_code != 200:
                return False
            data = response.json()
            matches = data["result"]
            if data["success"] is not True or not isinstance(matches, list) or len(matches) != 1:
                return False
            entry = matches[0]
            return bool(
                entry["hostname"] == hostname
                and entry["status"] == "active"
                and entry["ssl"]["status"] == "active"
            )
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError):
        return False


async def released_host(db: AsyncSession, hostname: str, tid: str, headers: list[str]) -> bool:
    """Accept only the trusted edge and the active owner's public release."""
    if (
        not _configured(hostname)
        or not settings.TOUR_MEDIA_ORIGIN_LOCKED
        or len(headers) != 1
        or not secrets.compare_digest(headers[0].encode(), settings.TOUR_HOST_EDGE_SECRET.encode())
        or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", tid)
    ):
        return False
    mapping = await get_domain_by_hostname(db, hostname)
    if not mapping or not mapping.verification_token:
        return False
    await db.rollback()
    if not await _check_dns_txt_record(
        hostname, mapping.verification_token
    ) or not await certificate_active(hostname):
        return False
    # DNS and certificate checks can take seconds. Reject a deleted, transferred,
    # re-challenged or unpublished mapping after they return.
    tour = await db.scalar(
        select(Tour)
        .join(CustomDomain, CustomDomain.user_id == Tour.user_id)
        .join(User, User.id == Tour.user_id)
        .where(
            CustomDomain.id == mapping.id,
            CustomDomain.user_id == mapping.user_id,
            CustomDomain.domain == hostname,
            CustomDomain.verification_token == mapping.verification_token,
            CustomDomain.verification_status == "verified",
            CustomDomain.ssl_status == "active",
            User.is_active.is_(True),
            Tour.id == tid,
            Tour.is_public.is_(True),
            Tour.visibility == TourVisibility.public,
        )
        .execution_options(populate_existing=True)
    )
    return bool(tour and live(tour) and tour.release_generation and tour.release_manifest)
