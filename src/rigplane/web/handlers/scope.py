"""Explicit subscriptions to the shared scope hub over WebSocket."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from rigplane.scope.hub import HubSubscription, ScopeHub
from rigplane.scope.models import GrantedSubscription, ScopeTarget, SourceCapabilities
from rigplane.ws import WS_OP_TEXT

from ..protocol import (  # noqa: TID251
    ScopeEnableResult,
    ScopeSourceCaps,
    decode_json,
    decode_scope_enable,
    decode_scope_subscription,
    decode_scope_target,
    decode_scope_unsubscribe,
    encode_json,
    encode_scope_enable_result,
    encode_scope_granted,
)
from ..transport import Connection, MediaBudget  # noqa: TID251

if TYPE_CHECKING:
    from ..server import WebServer  # noqa: TID251

__all__ = ["SCOPE_FEATURES", "ScopeHandler", "ScopeSourceCaps", "scope_source_caps"]
logger = logging.getLogger(__name__)
SCOPE_FEATURES = ("ext",)


def scope_source_caps(
    sources: ScopeHub | Mapping[str, SourceCapabilities],
) -> dict[str, ScopeSourceCaps]:
    capabilities: Mapping[str, SourceCapabilities]
    if isinstance(sources, ScopeHub):
        capabilities = {
            source_id: sources.capabilities(source_id)
            for source_id in sources.source_ids()
        }
    else:
        capabilities = sources
    result: dict[str, ScopeSourceCaps] = {}
    for source_id, caps in capabilities.items():
        result[source_id] = ScopeSourceCaps(
            resolution=caps.resolution,
            spanChoicesHz=list(caps.span_choices_hz),
            minSpanHz=caps.min_span_hz,
            maxSpanHz=caps.max_span_hz,
            maxFps=caps.max_fps,
        )
    return result


@dataclass
class _Stream:
    subscription: HubSubscription
    sender: asyncio.Task[None] | None = None


class ScopeHandler:
    """Carry granted control messages followed by hub-owned v2 binary frames."""

    def __init__(self, ws: Connection, server: WebServer | None = None) -> None:
        self._ws = ws
        self._server = server
        self._streams: dict[ScopeTarget, _Stream] = {}
        self._unknown_control_types: set[str] = set()
        # MOR-4532: the last requestSeq whose follow width was applied (per
        # connection: the client allocates one rising number across all its
        # targets) and, per target, the highest one sent as settled. A fresh
        # connection starts at 0, which is never a request.
        self._applied_seq = 0
        self._settled_seq: dict[ScopeTarget, int] = {}

    async def run(self) -> None:
        if self._server is not None:
            self._server.register_scope_handler(self)
        try:
            while True:
                opcode, payload = await self._ws.recv()
                if opcode == WS_OP_TEXT:
                    try:
                        await self._handle_control(payload.decode("utf-8"))
                    except UnicodeDecodeError:
                        continue
        except EOFError:
            pass
        finally:
            try:
                await self._unsubscribe()
            finally:
                if self._server is not None:
                    self._server.unregister_scope_handler(self)

    async def _unsubscribe(self, target: ScopeTarget | None = None) -> None:
        streams = (
            ([self._streams.pop(target)] if target in self._streams else [])
            if target is not None
            else list(self._streams.values())
        )
        if target is None:
            self._streams.clear()
        failure: BaseException | None = None
        for stream in streams:
            try:
                try:
                    if stream.sender is not None:
                        stream.sender.cancel()
                        try:
                            await stream.sender
                        except asyncio.CancelledError:
                            pass
                finally:
                    await stream.subscription.close()
            except BaseException as exc:
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure

    async def _enable(self) -> None:
        """The operator's explicit "turn the panorama on" (MOR-5640).

        Reads 0x27 0x10 (panel scope) and 0x27 0x11 (waveform output) and
        re-sends the enable only for what reads OFF — the deliberate user
        action that MAY write ``scope_on`` though the radio-is-authority
        adoption governs automatic writes. The automatic menu guard is
        untouched: it binds only the monitor's and the reconnect's writes.
        """
        session = (
            self._server._radio_scope_session if self._server is not None else None
        )
        if session is None:
            raise ValueError("scope control is unavailable")
        state = await session.user_enable()
        await self._ws.send_text(
            encode_scope_enable_result(
                ScopeEnableResult(
                    scope_on=state.scope_on,
                    output_on=state.output_on,
                    enabled=not state.scope_on or not state.output_on,
                )
            )
        )

    async def _handle_control(self, text: str) -> None:
        target: ScopeTarget | None = None
        try:
            message = decode_json(text)
            kind = message.get("type")
            if not isinstance(kind, str):
                raise ValueError("missing or invalid scope control type")
            if kind == "ping":
                await self._ws.send_text(encode_json({"type": "pong"}))
            elif kind == "unsubscribe":
                try:
                    target = decode_scope_target(text)
                except (KeyError, ValueError):
                    pass
                target = decode_scope_unsubscribe(text)
                await self._unsubscribe(target)
            elif kind == "enable":
                decode_scope_enable(text)
                await self._enable()
            elif kind == "subscribe":
                try:
                    target = decode_scope_target(text)
                except (KeyError, ValueError):
                    pass
                request = decode_scope_subscription(text)
                target = ScopeTarget(request.source_id, request.receiver)
                if self._server is None:
                    raise ValueError("scope source service is unavailable")
                if self._server._stopping:
                    raise RuntimeError("scope server is stopping")
                hub = self._server.scope_hub
                if request.source_id == "iq_fft":
                    self._server._register_iq_scope_source(hub)
                # Only a NEW requestSeq applies its follow width; a re-sent
                # subscription (resize, visibility, fps) and requestSeq 0
                # carry the width as context. No requestSeq: as before.
                applies = (
                    request.request_seq is None
                    or request.request_seq > self._applied_seq
                )
                subscription = await hub.subscribe(request, apply_width=applies)
                if applies and request.request_seq is not None:
                    self._applied_seq = request.request_seq
                try:
                    await self._unsubscribe(target)
                except BaseException:
                    await subscription.close()
                    raise
                stream = _Stream(subscription)
                self._streams[target] = stream
                grant = self._final(subscription.granted)
                try:
                    await self._ws.send_text(encode_scope_granted(grant))
                except BaseException:
                    await self._unsubscribe(target)
                    raise
                stream.sender = asyncio.create_task(self._sender(subscription, grant))
            else:
                if kind not in self._unknown_control_types:
                    self._unknown_control_types.add(kind)
                    logger.info("scope control type %r not supported; ignoring", kind)
        except Exception as exc:
            error: dict[str, object] = {"type": "error", "message": str(exc)}
            if target is not None:
                error.update(sourceId=target.source_id, receiver=target.receiver)
            await self._ws.send_text(encode_json(error))

    def _final(self, grant: GrantedSubscription) -> GrantedSubscription:
        """Settled is final per requestSeq and target (MOR-4532).

        Every grant this connection sends passes here: a requestSeq at or
        below the highest one already sent as settled for the same target
        (0 included) is sent settled, so a re-sent subscription can never
        send it back to pending. Another target's settled request says
        nothing about this one: targets coexist on one socket.
        """
        if grant.request_seq is None:
            return grant
        target = ScopeTarget(grant.source_id, grant.receiver)
        if grant.request_seq <= self._settled_seq.get(target, 0):
            return replace(grant, request_state="settled")
        if grant.request_state == "settled":
            self._settled_seq[target] = grant.request_seq
        return grant

    async def _sender(
        self, subscription: HubSubscription, sent: GrantedSubscription
    ) -> None:
        budget = self._ws if isinstance(self._ws, MediaBudget) else None
        skipped = 0
        try:
            while True:
                grant, data = await subscription.receive_delivery()
                if (
                    grant.request_state == "pending"
                    and subscription.granted.request_state == "settled"
                ):
                    # Buffered before this request settled; the hub already
                    # offered the settled frame behind it. Retire it rather
                    # than send its pre-request geometry under a settled grant.
                    continue
                grant = self._final(grant)
                # A regrant on a width change, and when the request settles
                # (MOR-4532: the re-sent grant is the only "settled" signal).
                if (grant.width, grant.request_state) != (
                    sent.width,
                    sent.request_state,
                ):
                    await self._ws.send_text(encode_scope_granted(grant))
                    sent = grant
                # A data channel takes every frame at once. On a slow link skip
                # this one: the next frame shows a newer spectrum, and a queued
                # one delays control on the shared association (MOR-6805).
                if budget is not None and not budget.admits_media(
                    len(data), after_audio=True
                ):
                    skipped += 1
                    if skipped == 1 or skipped % 500 == 0:
                        logger.warning(
                            "scope: slow link, skipped frame #%d instead of "
                            "queueing it",
                            skipped,
                        )
                    continue
                await self._ws.send_binary(data)
        except StopAsyncIteration:
            pass
        except Exception:
            logger.debug("scope sender failed", exc_info=True)
            await self._ws.close()
