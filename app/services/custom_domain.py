"""
Custom Domain service for managing branded tour URLs.

Handles domain ownership challenges and DNS verification.
"""

from __future__ import annotations

import re
import secrets
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, NotFoundException
from app.core.logging import get_logger
from app.models.tours import CustomDomain
from app.schemas.custom_domain import (
    CustomDomainCreate,
    CustomDomainResponse,
    CustomDomainVerification,
)
from app.schemas.pagination import keyset_filter, keyset_sort_value, trim_keyset_lookahead

logger = get_logger(__name__)


def generate_verification_token() -> str:
    """Generate a secure verification token for DNS TXT record."""
    return f"360ghar-verify-{secrets.token_hex(16)}"


async def create_custom_domain(
    db: AsyncSession,
    user_id: int,
    data: CustomDomainCreate,
) -> CustomDomainResponse:
    """
    Create a new custom domain for the user.

    Generates a verification token that must be added as a DNS TXT record.
    """
    # Check if domain already exists
    stmt = select(CustomDomain).where(CustomDomain.domain == data.domain)
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    if existing:
        if existing.user_id == user_id:
            # Return existing domain for this user
            return CustomDomainResponse.model_validate(existing)
        else:
            raise ConflictException(detail="Domain is already registered by another user")

    # Create new domain
    verification_token = generate_verification_token()
    domain = CustomDomain(
        user_id=user_id,
        domain=data.domain,
        verification_status="pending",
        ssl_status="pending",
        verification_token=verification_token,
    )

    db.add(domain)
    await db.commit()
    await db.refresh(domain)

    logger.info("Created custom domain %s for user %s", data.domain, user_id)
    return CustomDomainResponse.model_validate(domain)


async def get_custom_domain(
    db: AsyncSession,
    domain_id: str,
    user_id: int,
) -> CustomDomainResponse | None:
    """Get a custom domain by ID, ensuring user ownership."""
    stmt = select(CustomDomain).where(
        CustomDomain.id == domain_id,
        CustomDomain.user_id == user_id,
    )
    result = await db.execute(stmt)
    domain = result.scalar_one_or_none()

    if domain:
        return CustomDomainResponse.model_validate(domain)
    return None


async def get_user_domains_page(
    db: AsyncSession,
    user_id: int,
    cursor_payload: dict[str, Any],
    limit: int,
    include_total: bool = False,
) -> tuple[list[CustomDomainResponse], dict[str, Any] | None, int | None]:
    """One keyset page of a user's custom domains, newest first. total is set only with include_total."""
    total: int | None = None
    if include_total:
        total = int(
            (
                await db.execute(
                    select(func.count(CustomDomain.id)).where(CustomDomain.user_id == user_id)
                )
            ).scalar_one()
        )
    stmt = select(CustomDomain).where(CustomDomain.user_id == user_id)
    predicate = keyset_filter(
        CustomDomain.created_at, CustomDomain.id, cursor_payload, descending=True
    )
    if predicate is not None:
        stmt = stmt.where(predicate)
    stmt = stmt.order_by(CustomDomain.created_at.desc(), CustomDomain.id.desc()).limit(limit + 1)
    rows = list((await db.execute(stmt)).scalars().all())
    page, next_payload = trim_keyset_lookahead(
        rows,
        limit=limit,
        sort_value=lambda row: keyset_sort_value(row.created_at),
        item_id=lambda row: row.id,
    )
    return [CustomDomainResponse.model_validate(d) for d in page], next_payload, total


async def verify_domain(
    db: AsyncSession,
    domain_id: str,
    user_id: int,
) -> CustomDomainVerification:
    """
    Verify a custom domain by checking DNS TXT record.

    The user must add a TXT record to their DNS:
    _360ghar-verify.example.com -> verification_token
    """
    stmt = select(CustomDomain).where(
        CustomDomain.id == domain_id,
        CustomDomain.user_id == user_id,
    )
    result = await db.execute(stmt)
    domain = result.scalar_one_or_none()

    if not domain:
        raise NotFoundException(detail="Domain not found")

    from app.services.tour.hosted import certificate_active

    hostname, token = domain.domain, domain.verification_token
    await db.rollback()
    # A nullable legacy token cannot prove ownership. Issue a fresh challenge
    # instead of checking an empty string or accepting a partial TXT value.
    valid = _valid_challenge(token)
    verified = valid and await _check_dns_txt_record(hostname, token or "")
    active = verified and await certificate_active(hostname)
    domain = await db.scalar(stmt.with_for_update().execution_options(populate_existing=True))
    if not domain or (domain.domain, domain.verification_token) != (hostname, token):
        raise NotFoundException(detail="Domain challenge changed")

    if not valid:
        domain.verification_token = generate_verification_token()
        domain.verification_status = "pending"
        domain.ssl_status = "pending"
    # This is the last successful proof, not a health check. The hosted router
    # rechecks DNS and TLS on every request and denies any failed lookup.
    if verified:
        domain.verification_status = "verified"
    if active:
        domain.ssl_status = "active"
    name = f"_360ghar-verify.{hostname}"
    value = domain.verification_token or ""
    response = CustomDomainVerification(
        domain=hostname,
        is_verified=verified,
        verification_instructions=None
        if verified
        else f"Add a TXT record:\nName: {name}\nValue: {value}",
        txt_record_name=name,
        txt_record_value=value,
    )
    await db.commit()
    return response


def _valid_challenge(token: str | None) -> bool:
    return bool(token and re.fullmatch(r"360ghar-verify-[0-9a-f]{32}", token))


async def _check_dns_txt_record(domain: str, expected_token: str) -> bool:
    """Use one complete TXT record. DNS can split that record into chunks."""
    import dns.asyncresolver
    import dns.exception

    if not _valid_challenge(expected_token):
        return False
    try:
        answers = await dns.asyncresolver.resolve(
            f"_360ghar-verify.{domain}.", "TXT", lifetime=5, search=False
        )
        return any(
            secrets.compare_digest(b"".join(record.strings), expected_token.encode("ascii"))
            for record in answers
        )
    except (dns.exception.DNSException, OSError):
        return False


async def delete_custom_domain(
    db: AsyncSession,
    domain_id: str,
    user_id: int,
) -> bool:
    """Delete a custom domain."""
    stmt = select(CustomDomain).where(
        CustomDomain.id == domain_id,
        CustomDomain.user_id == user_id,
    )
    result = await db.execute(stmt)
    domain = result.scalar_one_or_none()

    if not domain:
        return False

    await db.delete(domain)
    await db.commit()

    logger.info("Deleted custom domain %s for user %s", domain.domain, user_id)
    return True


async def get_domain_by_hostname(
    db: AsyncSession,
    hostname: str,
) -> CustomDomainResponse | None:
    """
    Look up a custom domain by hostname.

    Used for routing requests from custom domains to the correct user's tours.
    """
    stmt = select(CustomDomain).where(
        CustomDomain.domain == hostname,
        CustomDomain.verification_status == "verified",
        CustomDomain.ssl_status == "active",
    )
    result = await db.execute(stmt)
    domain = result.scalar_one_or_none()

    if domain:
        return CustomDomainResponse.model_validate(domain)
    return None
