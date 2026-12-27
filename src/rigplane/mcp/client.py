"""Minimal HTTP client for a running rigplane web server.

Every request goes to the same endpoints the web UI and the documented
public API use -- the command path is not bypassed (upstream ruling on
MOR issue #4340: an MCP bridge must ride the existing command path).
"""

from __future__ import annotations

from typing import Any

import aiohttp


class RigplaneWebClient:
    """Async client for the rigplane web API surface the MCP tier needs."""

    def __init__(self, base_url: str, *, timeout_s: float = 30.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                headers={"User-Agent": "rigplane-mcp"},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session = await self._get_session()
        url = f"{self._base_url}{path}"
        async with session.request(method, url, json=json_body) as response:
            try:
                payload = await response.json(content_type=None)
            except ValueError as exc:
                raise ConnectionError(
                    f"rigplane web returned non-JSON {response.status} for {path}"
                ) from exc
            if not isinstance(payload, dict):
                raise ConnectionError(f"rigplane web returned a non-object for {path}")
            if response.status >= 400:
                error = payload.get("error") or f"http_{response.status}"
                message = payload.get("message") or ""
                raise CommandRefused(str(error), str(message))
            return payload

    async def get_capabilities(self) -> dict[str, Any]:
        """``GET /api/v1/capabilities`` -- the radio's published capability set."""
        return await self._request_json("GET", "/api/v1/capabilities")

    async def get_command_vocabulary(self) -> dict[str, Any]:
        """``GET /api/v1/commands/vocabulary`` -- the MOR-5020 client contract."""
        return await self._request_json("GET", "/api/v1/commands/vocabulary")

    async def get_state(self) -> dict[str, Any]:
        """``GET /api/v1/state`` -- the current projected radio state."""
        return await self._request_json("GET", "/api/v1/state")

    async def get_info(self) -> dict[str, Any]:
        """``GET /api/v1/info`` -- model, version, connection summary."""
        return await self._request_json("GET", "/api/v1/info")

    async def execute_command(
        self,
        name: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """``POST /api/v1/commands`` -- the same endpoint the web UI posts to.

        Returns the ``result`` payload of an acknowledged command. Raises
        :class:`CommandRefused` for any server-side refusal, and
        :class:`CommandFailed` when the command was accepted but reported
        ``ok: false``.
        """
        payload = await self._request_json(
            "POST",
            "/api/v1/commands",
            json_body={"name": name, "params": params},
        )
        if payload.get("ok"):
            result = payload.get("result")
            return result if isinstance(result, dict) else {"result": result}
        error = str(payload.get("error") or "command_failed")
        message = str(payload.get("message") or "")
        raise CommandFailed(error, message)


class CommandRefused(Exception):
    """The web layer refused the request before dispatch (HTTP error)."""

    def __init__(self, error: str, message: str = "") -> None:
        super().__init__(f"{error}: {message}" if message else error)
        self.error = error
        self.message = message


class CommandFailed(Exception):
    """The command reached dispatch but reported a failure."""

    def __init__(self, error: str, message: str = "") -> None:
        super().__init__(f"{error}: {message}" if message else error)
        self.error = error
        self.message = message
