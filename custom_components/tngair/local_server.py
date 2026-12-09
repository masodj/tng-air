"""Local HTTP/1.1 server (Local Push / Hybrid Proxy) and optional HTTPS TCP relay."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from email.utils import formatdate
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api.protocol import (
    FRAME_LEN,
    HANDSHAKE_IDLE,
    HANDSHAKE_WRITE,
    MUTATION_NONE,
    decode_frame,
    mutate_frame,
)
from .const import (
    HYBRID_FORWARD_TIMEOUT,
    MODE_HYBRID,
    MODE_LOCAL_READ_CLOUD_WRITE,
)

_LOGGER = logging.getLogger(__name__)

_HTTP_READ_TIMEOUT = 10.0
_LOCAL_RESPONSE_DELAY = 0.035  # Match ~35 ms cloud turnaround.
_MAX_HEADER_BYTES = 8192
_MAX_BODY_BYTES = 65536
_SAFE_PATH_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_STATUS_REASONS: dict[int, str] = {
    200: "OK",
    204: "No Content",
    400: "Bad Request",
    404: "Not Found",
    413: "Payload Too Large",
    500: "Internal Server Error",
}


@dataclass
class LocalDiagnostics:
    """Runtime switches for reverse-engineering experiments (not persisted)."""

    raw_log: bool = False
    # Applied to cloud responses carrying flag48=2 while forwarding.
    mutation: str = MUTATION_NONE
    mutation_cycles_left: int = 0
    # Minutes added to the time sent in locally built frames.
    time_offset_min: int = 0
    # One-shot 130B frame sent verbatim instead of the next response.
    inject_frame: bytes | None = None


def _format_ip_url(ip: str, port: int = 80) -> str:
    """Format an explicit IP literal for HTTP URLs (no DNS lookup)."""
    host = f"[{ip}]" if ":" in ip and not ip.startswith("[") else ip
    return f"http://{host}:{port}"


def _is_safe_segment(seg: str) -> bool:
    """Return True if a single URL path segment contains only safe identifier chars."""
    return bool(_SAFE_PATH_SEG_RE.fullmatch(seg)) and seg not in (".", "..")


def build_http11_response(
    status: int,
    body: bytes = b"",
    *,
    content_type: str | None = None,
    cache_control: str | None = None,
) -> bytes:
    """Build a complete HTTP/1.1 response in a single byte buffer for IIS parity."""
    reason = _STATUS_REASONS.get(status, "OK")
    lines = [f"HTTP/1.1 {status} {reason}"]
    if content_type is not None:
        lines.append(f"Content-Type: {content_type}")
    if cache_control is not None:
        lines.append(f"Cache-Control: {cache_control}")
    lines.append("Connection: close")
    if status != 204:
        lines.append(f"Content-Length: {len(body)}")
    header_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    return header_bytes + body


def build_comm_response(body: bytes) -> bytes:
    """Build a byte-for-byte IIS/ASP.NET HTTP/1.1 200 OK response for the pump."""
    date_hdr = formatdate(usegmt=True)
    header = (
        "HTTP/1.1 200 OK\r\n"
        "Cache-Control: no-cache\r\n"
        "Pragma: no-cache\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        "Expires: -1\r\n"
        "Server: Microsoft-IIS/10.0\r\n"
        "X-Powered-By: ASP.NET\r\n"
        "Referrer-Policy: no-referrer\r\n"
        "Strict-Transport-Security: max-age=15768000\r\n"
        "X-Frame-Options: deny\r\n"
        "X-XSS-Protection: 1; mode=block\r\n"
        "X-Content-Type-Options: nosniff\r\n"
        f"Date: {date_hdr}\r\n"
        "Connection: close\r\n"
        f"Content-Length: {len(body)}\r\n"
        "\r\n"
    ).encode("latin-1")
    return header + body


class TngAirLocalServer:
    """Lightweight raw asyncio HTTP/1.1 server receiving heat pump POSTs on port 80."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        host: str,
        port: int,
        mode: str,
        cloud_ip: str,
        enable_https_relay: bool,
        on_frame: Callable[[str, bytes], Awaitable[tuple[bytes, bool]]],
        software_cache: dict[str, dict[str, Any]],
        on_software_cache_update: Callable[[], Awaitable[None]],
        diagnostics: LocalDiagnostics | None = None,
    ) -> None:
        """Initialize server configuration and callbacks."""
        self._hass = hass
        self._host = host
        self._port = port
        self._mode = mode
        self._cloud_ip = cloud_ip
        self._enable_https_relay = enable_https_relay
        self._on_frame = on_frame
        self._software_cache = software_cache
        self._on_software_cache_update = on_software_cache_update
        self._diag = diagnostics or LocalDiagnostics()
        # Keys already reported at WARNING; repeats drop to DEBUG (port 80 noise).
        self._warned: set[str] = set()

        self._http_server: asyncio.Server | None = None
        self._http_tasks: set[asyncio.Task[Any]] = set()
        self._https_server: asyncio.Server | None = None
        self._relay_tasks: set[asyncio.Task[Any]] = set()

    @property
    def _forwards_to_cloud(self) -> bool:
        """True when this mode relays non-overridden frames to upstream cloud_ip."""
        return (
            self._mode in (MODE_LOCAL_READ_CLOUD_WRITE, MODE_HYBRID)
            and bool(self._cloud_ip)
        )

    async def async_start(self) -> None:
        """Start the HTTP/1.1 server (and optional 443 TCP relay)."""
        self._http_server = await asyncio.start_server(
            self._handle_http_client,
            host=self._host,
            port=self._port,
            reuse_address=True,
        )
        _LOGGER.info(
            "TnG-Air local HTTP/1.1 server listening on %s:%s (mode=%s)",
            self._host,
            self._port,
            self._mode,
        )

        if self._enable_https_relay and self._cloud_ip:
            await self._async_start_https_relay()

    async def async_stop(self) -> None:
        """Cleanly stop the HTTPS relay and HTTP/1.1 server."""
        for srv in (self._https_server, self._http_server):
            if srv is not None:
                srv.close()
                try:
                    await srv.wait_closed()
                except Exception:  # noqa: BLE001
                    pass
        self._https_server = None
        self._http_server = None

        pending_tasks = list(self._relay_tasks) + list(self._http_tasks)
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        self._relay_tasks.clear()
        self._http_tasks.clear()

    async def _handle_http_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Parse one HTTP/1.0 or HTTP/1.1 request and send an atomic HTTP/1.1 response."""
        task = asyncio.current_task()
        if task is not None:
            self._http_tasks.add(task)

        try:
            sock = writer.get_extra_info("socket")
            if sock is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass

            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                remaining = _MAX_HEADER_BYTES - len(buf)
                if remaining <= 0:
                    writer.write(
                        build_http11_response(
                            413,
                            b"Headers too large",
                            content_type="text/plain; charset=utf-8",
                        )
                    )
                    await writer.drain()
                    return
                chunk = await asyncio.wait_for(
                    reader.read(min(4096, remaining)),
                    timeout=_HTTP_READ_TIMEOUT,
                )
                if not chunk:
                    return
                buf.extend(chunk)

            header_end = buf.index(b"\r\n\r\n")
            header_raw = bytes(buf[:header_end])
            body_buf = bytearray(buf[header_end + 4 :])

            lines = header_raw.split(b"\r\n")
            req_parts = lines[0].decode("latin-1").split()
            if len(req_parts) < 2:
                writer.write(
                    build_http11_response(
                        400,
                        b"Bad request line",
                        content_type="text/plain; charset=utf-8",
                    )
                )
                await writer.drain()
                return
            method = req_parts[0].upper()
            path = req_parts[1].split("?", 1)[0]

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if b":" in line:
                    name, val = line.split(b":", 1)
                    headers[name.decode("latin-1").strip().lower()] = val.decode(
                        "latin-1"
                    ).strip()

            if headers.get("expect", "").lower() == "100-continue":
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                await writer.drain()

            content_length = 0
            if "content-length" in headers:
                try:
                    content_length = int(headers["content-length"])
                except ValueError:
                    writer.write(
                        build_http11_response(
                            400,
                            b"Invalid Content-Length",
                            content_type="text/plain; charset=utf-8",
                        )
                    )
                    await writer.drain()
                    return
                if content_length < 0 or content_length > _MAX_BODY_BYTES:
                    writer.write(
                        build_http11_response(
                            413,
                            b"Payload Too Large",
                            content_type="text/plain; charset=utf-8",
                        )
                    )
                    await writer.drain()
                    return

            while len(body_buf) < content_length:
                chunk = await asyncio.wait_for(
                    reader.read(content_length - len(body_buf)),
                    timeout=_HTTP_READ_TIMEOUT,
                )
                if not chunk:
                    break
                body_buf.extend(chunk)

            body = bytes(body_buf[:content_length]) if content_length else bytes(body_buf)
            segs = [s for s in path.split("/") if s]

            if (
                method == "POST"
                and len(segs) == 3
                and segs[0].lower() == "api"
                and segs[1].lower() == "communication"
            ):
                if _is_safe_segment(segs[2]):
                    resp_bytes = await self._handle_comm(segs[2], body)
                else:
                    resp_bytes = build_http11_response(
                        400,
                        b"Invalid path segment",
                        content_type="text/plain; charset=utf-8",
                    )
            elif (
                method == "GET"
                and len(segs) == 4
                and segs[0].lower() == "api"
                and segs[1].lower() in ("software_eth", "software")
            ):
                if _is_safe_segment(segs[2]) and _is_safe_segment(segs[3]):
                    resp_bytes = await self._handle_software(
                        segs[1].lower(), segs[2], segs[3]
                    )
                else:
                    resp_bytes = build_http11_response(
                        400,
                        b"Invalid path segment",
                        content_type="text/plain; charset=utf-8",
                    )
            else:
                self._log_once(
                    f"404 {method} {path}",
                    "Unhandled request from %s: %s %s (%s body bytes) -> 404",
                    writer.get_extra_info("peername"),
                    method,
                    path,
                    len(body),
                )
                resp_bytes = build_http11_response(
                    404,
                    b"Not Found",
                    content_type="text/plain; charset=utf-8",
                )

            writer.write(resp_bytes)
            await writer.drain()
            try:
                if writer.can_write_eof():
                    writer.write_eof()
            except OSError:
                pass
        except (
            asyncio.TimeoutError,
            ConnectionResetError,
            BrokenPipeError,
            OSError,
            asyncio.CancelledError,
        ) as err:
            _LOGGER.debug("HTTP client session ended cleanly/aborted: %s", err)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unhandled error handling heat pump HTTP request")
            try:
                writer.write(
                    build_http11_response(
                        500,
                        b"Internal Server Error",
                        content_type="text/plain; charset=utf-8",
                    )
                )
                await writer.drain()
            except Exception:  # noqa: BLE001
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            if task is not None:
                self._http_tasks.discard(task)

    async def _handle_comm(self, device_id: str, raw: bytes) -> bytes:
        """Handle ``POST /api/Communication/<device_id>`` (130B binary frame)."""
        if len(raw) != FRAME_LEN:
            self._log_once(
                f"len {device_id} {len(raw)}",
                "Communication POST from %s has %s body bytes (expected %s) -> 400",
                device_id,
                len(raw),
                FRAME_LEN,
            )
            return build_http11_response(
                400,
                f"Expected {FRAME_LEN} bytes, got {len(raw)}".encode("utf-8"),
                content_type="text/plain; charset=utf-8",
            )

        try:
            local_rsp_raw, should_forward = await self._on_frame(device_id, raw)
        except ValueError as err:
            _LOGGER.warning("Invalid frame from %s: %s", device_id, err)
            return build_http11_response(
                400,
                str(err).encode("utf-8"),
                content_type="text/plain; charset=utf-8",
            )

        diag = self._diag
        # Inject only into an idle cycle: never in place of a local command or
        # of the reply to a pump confirmation the coordinator already acted on.
        if (
            diag.inject_frame is not None
            and should_forward
            and decode_frame(raw)[0][48] == HANDSHAKE_IDLE
        ):
            frame = diag.inject_frame
            diag.inject_frame = None
            _LOGGER.warning("DIAG: sending injected frame to %s verbatim", device_id)
            self._log_raw(device_id, raw, frame, "injected")
            await asyncio.sleep(_LOCAL_RESPONSE_DELAY)
            return build_comm_response(f'"{frame.hex().upper()}"'.encode("ascii"))

        if self._forwards_to_cloud and should_forward:
            upstream_body = await self._forward_comm(device_id, raw)
            if upstream_body is not None:
                upstream_frame = self._parse_upstream(upstream_body)
                mutated = self._maybe_mutate(device_id, upstream_frame)
                if mutated is not None:
                    self._log_raw(device_id, raw, mutated, "cloud-mutated")
                    return build_comm_response(
                        f'"{mutated.hex().upper()}"'.encode("ascii")
                    )
                if upstream_frame is None:
                    # Not a valid 130B frame: keep the bytes the pump really got.
                    self._log_raw(device_id, raw, upstream_body, "cloud-unparsed")
                else:
                    self._log_raw(device_id, raw, upstream_frame, "cloud")
                return build_comm_response(upstream_body)

        self._log_raw(device_id, raw, local_rsp_raw, "local")
        await asyncio.sleep(_LOCAL_RESPONSE_DELAY)
        hex_payload = f'"{local_rsp_raw.hex().upper()}"'.encode("ascii")
        return build_comm_response(hex_payload)

    @staticmethod
    def _parse_upstream(body: bytes) -> bytes | None:
        """Extract the 130B frame from the cloud's ``"<hex>"`` body, if valid."""
        try:
            frame = bytes.fromhex(body.decode("ascii").strip().strip('"'))
            decode_frame(frame)
        except (ValueError, UnicodeDecodeError):
            return None
        return frame

    def _maybe_mutate(self, device_id: str, frame: bytes | None) -> bytes | None:
        """Mutate a cloud write frame (flag48=2) if a diagnostic trial is active."""
        diag = self._diag
        if (
            frame is None
            or diag.mutation == MUTATION_NONE
            or diag.mutation_cycles_left <= 0
        ):
            return None
        plain, key = decode_frame(frame)
        if plain[48] != HANDSHAKE_WRITE:
            return None
        try:
            mutated = mutate_frame(frame, diag.mutation)
        except Exception:  # noqa: BLE001 - diagnostics must never break the relay
            _LOGGER.exception(
                "DIAG: mutation %s failed for %s; passing cloud frame unmodified",
                diag.mutation,
                device_id,
            )
            return None
        diag.mutation_cycles_left -= 1
        _LOGGER.warning(
            "DIAG: cloud write frame for %s mutated (%s): k %#04x -> %#04x, "
            "identical=%s, cycles left=%s",
            device_id,
            diag.mutation,
            key,
            decode_frame(mutated)[1],
            mutated == frame,
            diag.mutation_cycles_left,
        )
        if diag.mutation_cycles_left <= 0:
            _LOGGER.warning(
                "DIAG: mutation trial for %s finished; next cloud write passes unmodified",
                device_id,
            )
        return mutated

    def _log_once(self, key: str, msg: str, *args: object) -> None:
        """Log at WARNING the first time ``key`` is seen, at DEBUG afterwards."""
        if key in self._warned or len(self._warned) >= 200:
            _LOGGER.debug(msg, *args)
            return
        self._warned.add(key)
        _LOGGER.warning(msg, *args)

    def _log_raw(
        self, device_id: str, req: bytes, rsp: bytes | None, source: str
    ) -> None:
        """Log both wire frames of one cycle for offline key analysis."""
        if not self._diag.raw_log:
            return
        _LOGGER.info(
            "RAW %s src=%s req=%s rsp=%s",
            device_id,
            source,
            req.hex(),
            rsp.hex() if rsp is not None else "-",
        )

    async def _forward_comm(self, device_id: str, raw: bytes) -> bytes | None:
        """Forward a 130B frame directly to explicit cloud_ip (never DNS)."""
        url = f"{_format_ip_url(self._cloud_ip, 80)}/api/Communication/{device_id}"
        session = async_get_clientsession(self._hass)
        try:
            async with session.post(
                url,
                data=raw,
                headers={
                    "Host": "tngsmart.cz",
                    "Content-Type": "application/binary",
                    "Connection": "close",
                },
                timeout=aiohttp.ClientTimeout(total=HYBRID_FORWARD_TIMEOUT),
            ) as resp:
                if resp.status == 200:
                    body = await resp.read()
                    if body:
                        return body
                _LOGGER.debug(
                    "Cloud forward for %s returned status %s; using local fallback",
                    device_id,
                    resp.status,
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug(
                "Cloud forward for %s failed (%s); using local fallback",
                device_id,
                err,
            )
        return None

    async def _handle_software(
        self, endpoint: str, device_id: str, version: str
    ) -> bytes:
        """Handle ``GET /api/software[_eth]/<device_id>/<version>`` safely."""
        cache_key = f"{endpoint}/{device_id}/{version}"
        legacy_key = f"{device_id}/{version}"

        if self._forwards_to_cloud:
            url = (
                f"{_format_ip_url(self._cloud_ip, 80)}"
                f"/api/{endpoint}/{device_id}/{version}"
            )
            session = async_get_clientsession(self._hass)
            try:
                async with session.get(
                    url,
                    headers={"Host": "tngsmart.cz", "Connection": "close"},
                    timeout=aiohttp.ClientTimeout(total=HYBRID_FORWARD_TIMEOUT),
                ) as resp:
                    if resp.status == 200:
                        body = await resp.read()
                        ctype = resp.headers.get(
                            "Content-Type", "application/octet-stream"
                        )
                        self._software_cache[cache_key] = {
                            "body_b64": base64.b64encode(body).decode("ascii"),
                            "content_type": ctype,
                        }
                        await self._on_software_cache_update()
                        return build_http11_response(200, body, content_type=ctype)
                    if resp.status == 204:
                        return build_http11_response(204)
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                _LOGGER.debug(
                    "Cloud %s check failed (%s); checking cache", endpoint, err
                )

        cached = self._software_cache.get(cache_key) or self._software_cache.get(
            legacy_key
        )
        if cached and isinstance(cached.get("body_b64"), str):
            try:
                body = base64.b64decode(cached["body_b64"])
                ctype = cached.get("content_type", "application/octet-stream")
                return build_http11_response(200, body, content_type=ctype)
            except Exception:  # noqa: BLE001
                pass

        return build_http11_response(204)

    async def _async_start_https_relay(self) -> None:
        """Optionally forward TCP 443 -> <cloud_ip>:443 so browsers still load tngsmart.cz."""
        try:
            self._https_server = await asyncio.start_server(
                self._handle_https_client,
                host=self._host,
                port=443,
                reuse_address=True,
            )
            _LOGGER.info(
                "TnG-Air HTTPS TCP relay listening on %s:443 -> %s:443",
                self._host,
                self._cloud_ip,
            )
        except OSError as err:
            _LOGGER.warning(
                "Could not bind optional HTTPS relay on %s:443 (%s); continuing without relay",
                self._host,
                err,
            )

    async def _handle_https_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        """Bidirectional TCP pipe from local client to <cloud_ip>:443."""
        task = asyncio.current_task()
        if task is not None:
            self._relay_tasks.add(task)

        upstream_writer: asyncio.StreamWriter | None = None
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(self._cloud_ip, 443),
                timeout=5.0,
            )
            await asyncio.gather(
                self._pipe(client_reader, upstream_writer),
                self._pipe(upstream_reader, client_writer),
                return_exceptions=True,
            )
        except (OSError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        finally:
            for writer in (client_writer, upstream_writer):
                if writer is not None:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:  # noqa: BLE001
                        pass
            if task is not None:
                self._relay_tasks.discard(task)

    @staticmethod
    async def _pipe(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Copy bytes until EOF or error."""
        try:
            while True:
                chunk = await reader.read(16384)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        except (OSError, asyncio.CancelledError):
            pass
