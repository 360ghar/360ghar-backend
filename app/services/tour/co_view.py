"""Ephemeral owner-led scene sync. Only release and scene IDs enter room state."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from time import monotonic

from fastapi import WebSocket, WebSocketDisconnect
from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from sqlalchemy import select

from app.config import settings
from app.core.auth import verify_supabase_token
from app.core.database import AsyncSessionLocal
from app.models.tours import Scene, Tour
from app.models.users import User
from app.services.tour.delivery import token_for
from app.services.tour.publication import live

MAX_SECONDS = 1800
IDLE_SECONDS = 60
CHECK_SECONDS = 5


class Denied(Exception):
    """Do not distinguish missing, private, revoked, or wrong-owner rooms."""


async def _release(tour_id: str, scene: str, owner: str | None = None) -> str:
    if not settings.TOUR_MEDIA_ORIGIN_LOCKED or not re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", scene):
        raise Denied
    stmt = (
        select(Tour, Scene.image_url)
        .join(Scene, Scene.tour_id == Tour.id)
        .join(User, User.id == Tour.user_id)
        .where(Tour.id == tour_id, Scene.id == scene, User.is_active.is_(True))
    )
    if owner is not None:
        stmt = stmt.where(User.supabase_user_id == owner)
    async with AsyncSessionLocal() as db:
        row = (await db.execute(stmt)).one_or_none()
        if row:
            tour, image = row
            if (
                live(tour)
                and tour.release_generation
                and image
                and token_for(image) in (tour.release_manifest or {})
            ):
                return str(tour.release_generation)
    raise Denied


def _room(invite: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", invite):
        raise Denied
    return settings.CACHE_KEY_PREFIX + "co-view:" + hashlib.sha256(invite.encode()).hexdigest()


async def _read(ws: WebSocket, limit: int = 256) -> dict[str, str]:
    packet = await ws.receive()
    if packet["type"] == "websocket.disconnect":
        raise WebSocketDisconnect
    raw = packet.get("text")
    if not isinstance(raw, str) or len(raw.encode()) > limit:
        raise Denied
    try:
        frame = json.loads(raw)
    except (ValueError, RecursionError):
        raise Denied from None
    if not isinstance(frame, dict) or not all(isinstance(v, str) for v in frame.values()):
        raise Denied
    return frame


async def _events(
    ws: WebSocket, sub: PubSub | None = None
) -> AsyncGenerator[dict[str, str] | None]:
    """Wake on input, Redis notifications or periodic release checks (missed messages)."""
    last = started = monotonic()
    count = 0

    async def wait_for_update() -> None:
        if sub is not None:
            await sub.get_message(ignore_subscribe_messages=True, timeout=CHECK_SECONDS)
        else:
            await asyncio.sleep(CHECK_SECONDS)

    reader = asyncio.create_task(_read(ws))
    wake = asyncio.create_task(wait_for_update())
    try:
        while monotonic() - last < IDLE_SECONDS:
            done, _ = await asyncio.wait([reader, wake], return_when=asyncio.FIRST_COMPLETED)
            if reader in done:
                frame = reader.result()
                last = monotonic()
                if last - started >= 1:
                    started, count = last, 0
                count += 1
                if count > 5:
                    raise Denied
                if frame == {"type": "ping"}:
                    await ws.send_json({"type": "pong"})
                else:
                    yield frame
                reader = asyncio.create_task(_read(ws))
            if wake in done:
                wake.result()
                yield None
                wake = asyncio.create_task(wait_for_update())
    finally:
        reader.cancel()
        wake.cancel()
        await asyncio.gather(reader, wake, return_exceptions=True)


async def _host(ws: WebSocket, redis: Redis, tid: str, first: dict[str, str]) -> None:
    user = await verify_supabase_token(first.pop("token"))
    owner = user.get("id") if user else None
    if not isinstance(owner, str) or not owner:
        raise Denied
    scene = first["scene_id"]
    generation = await _release(tid, scene, owner)
    invite = secrets.token_urlsafe(32)
    key = _room(invite)
    if not await redis.set(key, json.dumps([tid, generation, scene]), ex=IDLE_SECONDS, nx=True):
        raise Denied
    try:
        await ws.send_json(
            {"type": "ready", "invite": invite, "expires_in": MAX_SECONDS, "scene_id": scene}
        )
        async with aclosing(_events(ws)) as events:
            async for frame in events:
                if frame == {"type": "end"}:
                    return
                if frame is not None:
                    if frame.keys() != {"type", "scene_id"} or frame["type"] != "scene":
                        raise Denied
                    scene = frame["scene_id"]
                if await _release(tid, scene, owner) != generation:
                    raise Denied
                if not await redis.set(
                    key, json.dumps([tid, generation, scene]), ex=IDLE_SECONDS, xx=True
                ):
                    raise Denied
                if frame is not None:
                    await redis.publish(key, "update")
                    await ws.send_json({"type": "scene", "scene_id": scene})
    finally:
        await redis.delete(key)
        await redis.publish(key, "end")


async def _follow(ws: WebSocket, redis: Redis, tid: str, invite: str) -> None:
    key = _room(invite)
    async with redis.pubsub() as sub:
        await sub.subscribe(key)
        previous = None
        async with aclosing(_events(ws, sub)) as events:
            while True:
                # Notifications are hints only. Never relay a publisher's payload.
                value = await redis.get(key)
                if not value:
                    if previous is None:
                        raise Denied
                    return
                room_tid, generation, scene = json.loads(value)
                if room_tid != tid or await _release(tid, scene) != generation:
                    raise Denied
                if previous != scene:
                    await ws.send_json({"type": "scene", "scene_id": scene})
                    previous = scene
                event = await anext(events, {"type": "end"})
                if event == {"type": "end"}:
                    return
                if event is not None:
                    raise Denied


async def serve(ws: WebSocket, tour_id: str, client_ip: str) -> None:
    await ws.accept()
    code = 1000
    try:
        if ws.query_params or len(tour_id) > 36:
            raise Denied
        if not settings.REDIS_URL:
            await ws.close(code=1013)
            return
        async with Redis.from_url(
            settings.REDIS_URL, socket_connect_timeout=2, socket_timeout=7, max_connections=2
        ) as redis:
            # Separate budget before any token verification or database work.
            bucket = (
                settings.CACHE_KEY_PREFIX
                + "co-view-rate:"
                + hashlib.sha256(client_ip.encode()).hexdigest()
            )
            async with redis.pipeline() as pipe:
                pipe.incr(bucket)
                pipe.expire(bucket, 60, nx=True)
                attempts, _ = await pipe.execute()
            if attempts > 30:
                raise Denied
            try:
                first = await asyncio.wait_for(_read(ws, 8192), timeout=10)
            except TimeoutError:
                raise Denied from None
            async with asyncio.timeout(MAX_SECONDS) as lifetime:
                try:
                    if first.keys() == {"type", "token", "scene_id"} and first["type"] == "host":
                        await _host(ws, redis, tour_id, first)
                    elif first.keys() == {"type", "invite"} and first["type"] == "join":
                        await _follow(ws, redis, tour_id, first["invite"])
                    else:
                        raise Denied
                finally:
                    if lifetime.expired():
                        code = 4408
    except WebSocketDisconnect:
        return
    except Denied:
        code = 4403
    except Exception:
        # No exception details: an invalid frame can contain credentials.
        if code != 4408:
            code = 1013
    with suppress(RuntimeError, OSError, WebSocketDisconnect):
        if code in (1000, 4408):
            await ws.send_json({"type": "end"})
        await ws.close(code=code)
