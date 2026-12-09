"""Data update coordinator for TnG-Air (Cloud, Hybrid Proxy, and Local Offline)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import logging
import time
from typing import Any, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    BasicSettings,
    HeatPumpSnapshot,
    LocalCommand,
    LocalTelemetry,
    ThermostatSettings,
    TngAirAuthError,
    TngAirClient,
    TngAirError,
    TngAirPendingError,
    build_response_plain,
    decode_frame,
    decode_telemetry,
    encode_frame,
)
from .api.protocol import HANDSHAKE_CONFIRMED, HANDSHAKE_IDLE, derive_key_salt
from .const import (
    CONF_CLOUD_IP,
    CONF_CONNECTION_MODE,
    CONF_ENABLE_HTTPS_RELAY,
    CONF_LOCAL_HOST,
    CONF_LOCAL_PORT,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
    DEFAULT_CLOUD_IP,
    DEFAULT_ENABLE_HTTPS_RELAY,
    DEFAULT_LOCAL_HOST,
    DEFAULT_LOCAL_PORT,
    DEFAULT_POOL_TEMP,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_VACATION_TEMP,
    DOMAIN,
    LOCAL_PENDING_MAX_CYCLES,
    LOCAL_STATE_STORE_VERSION,
    MODE_CLOUD,
    MODE_HYBRID,
    MODE_LOCAL_OFFLINE,
    MODE_LOCAL_READ_CLOUD_WRITE,
    VACATION_STORE_VERSION,
)
from .local_server import LocalDiagnostics, TngAirLocalServer

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")
_LOCAL_SAVE_INTERVAL_S = 600.0  # Throttle periodic plaintext cache writes to disk.
_CLOUD_WRITE_PENDING_TTL_S = 180.0


@dataclass
class VacationState:
    """Persisted Vacation mode state and saved pre-vacation values per pump."""

    active: bool = False
    vacation_temp: float = DEFAULT_VACATION_TEMP
    turn_off_boiler: bool = True
    saved_day_temp: float | None = None
    saved_night_temp: float | None = None
    saved_day_night_enabled: bool | None = None
    saved_boiler_on: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict for HA Store."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VacationState:
        """Restore from HA Store dict, falling back safely on missing keys."""
        return cls(
            active=bool(data.get("active", False)),
            vacation_temp=float(data.get("vacation_temp", DEFAULT_VACATION_TEMP)),
            turn_off_boiler=bool(data.get("turn_off_boiler", True)),
            saved_day_temp=data.get("saved_day_temp"),
            saved_night_temp=data.get("saved_night_temp"),
            saved_day_night_enabled=data.get("saved_day_night_enabled"),
            saved_boiler_on=data.get("saved_boiler_on"),
        )


@dataclass
class PendingLocalCommand:
    """A queued or in-flight local write awaiting pump confirmation."""

    command: LocalCommand
    state: str = "queued"  # "queued" | "sent"
    sent_cycles: int = 0


def _format_local_command(cmd: LocalCommand) -> str:
    """Return a compact string representation of non-None command overrides."""
    parts = [f"{key}={val}" for key, val in asdict(cmd).items() if val is not None]
    return ", ".join(parts) if parts else "<empty>"


class TngAirData:
    """One snapshot of all pump views, keyed for entity lookup."""

    def __init__(
        self,
        snapshots: dict[str, HeatPumpSnapshot],
        thermostats: dict[int, ThermostatSettings],
        basic_settings: dict[str, BasicSettings],
        local_telemetry: dict[str, LocalTelemetry] | None = None,
    ) -> None:
        """Store the views by heat-pump hash / thermostat id."""
        self.snapshots = snapshots
        self.thermostats = thermostats
        self.basic_settings = basic_settings
        self.local_telemetry = local_telemetry if local_telemetry is not None else {}


class TngAirCoordinator(DataUpdateCoordinator[TngAirData]):
    """Coordinates cloud polling or local push/proxy server and serialized writes."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise the coordinator from a config entry."""
        self.entry = entry
        self.connection_mode = str(
            self._opt_or_data(CONF_CONNECTION_MODE, MODE_CLOUD)
        )
        self.local_host = str(
            self._opt_or_data(CONF_LOCAL_HOST, DEFAULT_LOCAL_HOST)
        )
        self.local_port = int(
            self._opt_or_data(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT)
        )
        self.cloud_ip = str(self._opt_or_data(CONF_CLOUD_IP, DEFAULT_CLOUD_IP))
        self.enable_https_relay = bool(
            self._opt_or_data(CONF_ENABLE_HTTPS_RELAY, DEFAULT_ENABLE_HTTPS_RELAY)
        )

        scan_interval = int(
            self._opt_or_data(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )
        update_interval = (
            timedelta(seconds=scan_interval)
            if self.connection_mode == MODE_CLOUD
            else None
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=update_interval,
        )

        username = entry.data.get(CONF_USERNAME)
        password = entry.data.get(CONF_PASSWORD)
        self.client: TngAirClient | None = (
            TngAirClient(async_get_clientsession(hass), username, password)
            if username and password
            else None
        )
        self._login_lock = asyncio.Lock()
        self._login_generation = 0
        self._write_locks: dict[str, asyncio.Lock] = {}

        self._vacation_store: Store[dict[str, dict[str, Any]]] = Store(
            hass, VACATION_STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.vacation"
        )
        self._vacation: dict[str, VacationState] = {}

        self._local_store: Store[dict[str, Any]] = Store(
            hass, LOCAL_STATE_STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.local"
        )
        self._mac_to_hash: dict[str, str] = {}
        self._known_pumps: dict[str, dict[str, Any]] = {}
        self._software_cache: dict[str, dict[str, Any]] = {}
        self._pending_local: dict[str, PendingLocalCommand] = {}
        self._cloud_write_pending: dict[str, float] = {}
        self._local_dirty = False
        self._last_local_save = 0.0
        self._local_server: TngAirLocalServer | None = None
        self.diagnostics = LocalDiagnostics()

    def _opt_or_data(self, key: str, default: Any) -> Any:
        if key in self.entry.options:
            return self.entry.options[key]
        return self.entry.data.get(key, default)

    @property
    def is_local_mode(self) -> bool:
        """True when running the local HTTP listener to ingest 60s frames."""
        return self.connection_mode in (
            MODE_LOCAL_READ_CLOUD_WRITE,
            MODE_HYBRID,
            MODE_LOCAL_OFFLINE,
        )

    @property
    def uses_local_writes(self) -> bool:
        """True when control writes are queued locally rather than sent via cloud."""
        return self.connection_mode in (MODE_HYBRID, MODE_LOCAL_OFFLINE)

    def _lock_for(self, hp_hash: str) -> asyncio.Lock:
        """Return the per-pump write lock."""
        lock = self._write_locks.get(hp_hash)
        if lock is None:
            lock = asyncio.Lock()
            self._write_locks[hp_hash] = lock
        return lock

    async def async_load_state(self) -> None:
        """Load persisted Vacation mode and local pump metadata/cache."""
        raw_vac = await self._vacation_store.async_load()
        if isinstance(raw_vac, dict):
            self._vacation = {
                hp_hash: VacationState.from_dict(item)
                for hp_hash, item in raw_vac.items()
                if isinstance(item, dict)
            }

        raw_local = await self._local_store.async_load()
        if isinstance(raw_local, dict):
            mac_map = raw_local.get("mac_to_hash")
            if isinstance(mac_map, dict):
                self._mac_to_hash = {
                    str(k).upper(): str(v) for k, v in mac_map.items()
                }
            pumps = raw_local.get("known_pumps")
            if isinstance(pumps, dict):
                self._known_pumps = {
                    str(k): dict(v)
                    for k, v in pumps.items()
                    if isinstance(v, dict)
                }
            sw_cache = raw_local.get("software_cache")
            if isinstance(sw_cache, dict):
                self._software_cache = {
                    str(k): dict(v)
                    for k, v in sw_cache.items()
                    if isinstance(v, dict)
                }

        if self.is_local_mode and self._known_pumps:
            restored = self._restore_local_data_from_cache()
            if restored.snapshots:
                self.async_set_updated_data(restored)

    def _restore_local_data_from_cache(self) -> TngAirData:
        """Rebuild TngAirData from the last cached frames on HA startup."""
        snapshots: dict[str, HeatPumpSnapshot] = {}
        thermostats: dict[int, ThermostatSettings] = {}
        basic_settings: dict[str, BasicSettings] = {}
        local_telemetry: dict[str, LocalTelemetry] = {}

        for hp_hash, meta in self._known_pumps.items():
            plain_hex = meta.get("last_plain_hex")
            if not isinstance(plain_hex, str):
                continue
            try:
                plain = bytes.fromhex(plain_hex)
                telemetry = decode_telemetry(plain)
            except ValueError:
                continue

            thermostat_id = int(meta.get("thermostat_id") or 1)
            description = str(meta.get("description") or "TnG-Air")
            mac = str(meta.get("mac") or "")
            last_iso = meta.get("last_data_iso")
            last_dt: datetime | None = None
            if isinstance(last_iso, str):
                try:
                    last_dt = datetime.fromisoformat(last_iso)
                except ValueError:
                    last_dt = None

            snapshots[hp_hash] = telemetry.to_snapshot(
                hp_hash,
                description=description,
                thermostat_id=thermostat_id,
                last_data=last_dt,
            )
            thermostats[thermostat_id] = telemetry.to_thermostat(
                hp_hash, thermostat_id=thermostat_id, pending=False
            )
            basic_settings[hp_hash] = telemetry.to_basic_settings(
                hp_hash, mac=mac, pending=False, default_pool_temp=DEFAULT_POOL_TEMP
            )
            local_telemetry[hp_hash] = telemetry

        return TngAirData(
            snapshots=snapshots,
            thermostats=thermostats,
            basic_settings=basic_settings,
            local_telemetry=local_telemetry,
        )

    async def _async_save_local_state(self, *, force: bool = False) -> None:
        """Persist local pump mappings, software cache, and latest frames."""
        now = time.monotonic()
        if not force and (
            not self._local_dirty or (now - self._last_local_save) < _LOCAL_SAVE_INTERVAL_S
        ):
            return
        payload = {
            "mac_to_hash": self._mac_to_hash,
            "known_pumps": self._known_pumps,
            "software_cache": self._software_cache,
        }
        await self._local_store.async_save(payload)
        self._local_dirty = False
        self._last_local_save = now

    async def _async_on_software_cache_update(self) -> None:
        """Persist updated firmware check cache immediately."""
        self._local_dirty = True
        await self._async_save_local_state(force=True)

    def get_vacation_state(self, hp_hash: str) -> VacationState:
        """Return the Vacation state for ``hp_hash``, initializing if absent."""
        state = self._vacation.get(hp_hash)
        if state is None:
            state = VacationState()
            self._vacation[hp_hash] = state
        return state

    async def _async_save_vacation_state(self) -> None:
        """Persist Vacation mode states to HA storage."""
        payload = {
            hp_hash: state.to_dict() for hp_hash, state in self._vacation.items()
        }
        await self._vacation_store.async_save(payload)

    # --- Local server lifecycle -------------------------------------------

    async def async_start_local_server(self) -> None:
        """Start the local HTTP listener (and optional 443 relay)."""
        if not self.is_local_mode or self._local_server is not None:
            return
        server = TngAirLocalServer(
            self.hass,
            host=self.local_host,
            port=self.local_port,
            mode=self.connection_mode,
            cloud_ip=self.cloud_ip,
            enable_https_relay=self.enable_https_relay,
            on_frame=self._async_handle_local_frame,
            software_cache=self._software_cache,
            on_software_cache_update=self._async_on_software_cache_update,
            diagnostics=self.diagnostics,
        )
        await server.async_start()
        self._local_server = server

    async def async_shutdown(self) -> None:
        """Stop the local HTTP listener and flush cached local metadata."""
        if self._local_server is not None:
            await self._local_server.async_stop()
            self._local_server = None
        if self._local_dirty:
            await self._async_save_local_state(force=True)

    # --- Local frame handling ---------------------------------------------

    def _resolve_local_pump(self, device_id: str) -> tuple[str, str] | None:
        """Resolve ``(hp_hash, mac)`` for an incoming local device_id."""
        mac = (
            device_id[-12:].upper()
            if len(device_id) >= 12
            else device_id.upper()
        )

        hp_hash = self._mac_to_hash.get(mac)
        if hp_hash is None:
            if self.data and len(self.data.snapshots) == 1:
                hp_hash = next(iter(self.data.snapshots))
            elif len(self._known_pumps) == 1:
                hp_hash = next(iter(self._known_pumps))
            else:
                # Preserve existing cloud device unique_id when migrating cloud -> local.
                dev_reg = dr.async_get(self.hass)
                entry_devices = dr.async_entries_for_config_entry(
                    dev_reg, self.entry.entry_id
                )
                tng_hashes = [
                    ident
                    for dev in entry_devices
                    for dom, ident in dev.identifiers
                    if dom == DOMAIN
                ]
                if len(tng_hashes) == 1:
                    hp_hash = tng_hashes[0]
                elif self.connection_mode == MODE_LOCAL_READ_CLOUD_WRITE:
                    # Cloud snapshot has not finished loading yet; forward without
                    # creating a temporary duplicate device under device_id.
                    return None
                else:
                    hp_hash = device_id
            self._mac_to_hash[mac] = hp_hash
            self._local_dirty = True

        meta = self._known_pumps.get(hp_hash)
        if meta is None:
            used_tids = {
                int(m.get("thermostat_id") or 0)
                for m in self._known_pumps.values()
            }
            next_tid = max(used_tids, default=0) + 1
            self._known_pumps[hp_hash] = {
                "description": "TnG-Air",
                "mac": mac,
                "device_id": device_id,
                "thermostat_id": next_tid,
            }
            self._local_dirty = True
            meta = self._known_pumps[hp_hash]
        else:
            if not meta.get("mac"):
                meta["mac"] = mac
                self._local_dirty = True
            if meta.get("device_id") != device_id:
                meta["device_id"] = device_id
                self._local_dirty = True

        return hp_hash, str(meta.get("mac") or mac)

    async def _async_handle_local_frame(
        self, device_id: str, raw: bytes
    ) -> tuple[bytes, bool]:
        """Decode an incoming 130B frame, push to HA, and return ``(rsp_raw, forward)``."""
        req_plain, req_k = decode_frame(raw)
        key_salt = derive_key_salt(raw, req_k)
        telemetry = decode_telemetry(req_plain)
        now_local = dt_util.now() + timedelta(
            minutes=self.diagnostics.time_offset_min
        )
        now_utc = dt_util.utcnow()

        resolved = self._resolve_local_pump(device_id)
        if resolved is None:
            rsp_plain = build_response_plain(
                req_plain,
                now_local,
                None,
                default_pool_temp=DEFAULT_POOL_TEMP,
            )
            return encode_frame(rsp_plain, key_salt=key_salt), True
        hp_hash, mac = resolved
        meta = self._known_pumps[hp_hash]
        thermostat_id = int(meta.get("thermostat_id") or 1)
        description = str(meta.get("description") or "TnG-Air")

        should_forward = True
        command_to_send: LocalCommand | None = None
        state_changed = False

        async with self._lock_for(hp_hash):
            pending_cmd = self._pending_local.get(hp_hash)

            if telemetry.handshake_flag == HANDSHAKE_CONFIRMED:
                self._cloud_write_pending.pop(hp_hash, None)
                if pending_cmd is not None:
                    self._pending_local.pop(hp_hash, None)
                    state_changed = True
                    # ACK our local command with flag48=0 without confusing cloud.
                    should_forward = False
                    _LOGGER.info(
                        "Heat pump %s confirmed local command (flag48=1 -> ACK 0)",
                        hp_hash,
                    )
            elif (
                telemetry.handshake_flag == HANDSHAKE_IDLE
                and pending_cmd is not None
            ):
                if pending_cmd.sent_cycles >= LOCAL_PENDING_MAX_CYCLES:
                    _LOGGER.warning(
                        "Local command for %s timed out after %s cycles without confirmation "
                        "(rx flag48=%s, day=%s, night=%s, cmd=%s)",
                        hp_hash,
                        pending_cmd.sent_cycles,
                        telemetry.handshake_flag,
                        telemetry.day_temperature,
                        telemetry.night_temperature,
                        _format_local_command(pending_cmd.command),
                    )
                    self._pending_local.pop(hp_hash, None)
                    state_changed = True
                else:
                    command_to_send = pending_cmd.command
                    pending_cmd.state = "sent"
                    pending_cmd.sent_cycles += 1
                    should_forward = False
                    _LOGGER.info(
                        "Sending local command to %s (attempt %s/%s, flag48=2): %s",
                        hp_hash,
                        pending_cmd.sent_cycles,
                        LOCAL_PENDING_MAX_CYCLES,
                        _format_local_command(command_to_send),
                    )

            rsp_plain = build_response_plain(
                req_plain,
                now_local,
                command_to_send,
                default_pool_temp=DEFAULT_POOL_TEMP,
            )
            cloud_pending_ts = self._cloud_write_pending.get(hp_hash)
            if (
                cloud_pending_ts is not None
                and (time.monotonic() - cloud_pending_ts) >= _CLOUD_WRITE_PENDING_TTL_S
            ):
                self._cloud_write_pending.pop(hp_hash, None)
                cloud_pending_ts = None
            is_pending = (
                hp_hash in self._pending_local or cloud_pending_ts is not None
            )

        meta["last_plain_hex"] = req_plain.hex()
        meta["last_data_iso"] = now_utc.isoformat()
        self._local_dirty = True
        await self._async_save_local_state(force=state_changed)

        current = self.data
        snapshots = dict(current.snapshots) if current else {}
        thermostats = dict(current.thermostats) if current else {}
        basic_settings = dict(current.basic_settings) if current else {}
        local_telemetry = dict(current.local_telemetry) if current else {}

        existing_ts = thermostats.get(thermostat_id)
        existing_weekly = existing_ts.weekly if existing_ts else None
        existing_basic = basic_settings.get(hp_hash)

        snapshots[hp_hash] = telemetry.to_snapshot(
            hp_hash,
            description=description,
            thermostat_id=thermostat_id,
            last_data=now_utc,
        )
        thermostats[thermostat_id] = telemetry.to_thermostat(
            hp_hash,
            thermostat_id=thermostat_id,
            pending=is_pending,
            existing_weekly=existing_weekly,
        )
        basic_settings[hp_hash] = telemetry.to_basic_settings(
            hp_hash,
            mac=mac,
            pending=is_pending,
            default_pool_temp=DEFAULT_POOL_TEMP,
            existing_basic=existing_basic,
        )
        local_telemetry[hp_hash] = telemetry

        self.async_set_updated_data(
            TngAirData(
                snapshots=snapshots,
                thermostats=thermostats,
                basic_settings=basic_settings,
                local_telemetry=local_telemetry,
            )
        )

        return encode_frame(rsp_plain, key_salt=key_salt), should_forward

    # --- Cloud polling & auth ---------------------------------------------

    async def _async_ensure_login(
        self, failed_generation: int | None = None
    ) -> None:
        """Log in if not authenticated or if the caller observed an expired session."""
        if self.client is None:
            raise ConfigEntryAuthFailed("Missing cloud credentials")
        async with self._login_lock:
            needs_login = not self.client.logged_in or (
                failed_generation is not None
                and self._login_generation == failed_generation
            )
            if needs_login:
                await self.client.async_login()
                self._login_generation += 1

    async def _async_with_reauth(self, fn: Callable[[], Awaitable[_T]]) -> _T:
        """Run an API call, transparently re-authenticating once on session expiry."""
        if self.client is None:
            raise ConfigEntryAuthFailed("Missing cloud credentials")
        await self._async_ensure_login()
        gen = self._login_generation
        try:
            return await fn()
        except TngAirAuthError:
            self.client.invalidate_session()
            await self._async_ensure_login(failed_generation=gen)
            return await fn()

    async def _async_update_data(self) -> TngAirData:
        """Fetch snapshots + thermostats + basic settings (cloud / local+cloud)."""
        if self.uses_local_writes:
            return (
                self.data
                if self.data is not None
                else TngAirData({}, {}, {}, {})
            )
        if (
            self.connection_mode == MODE_LOCAL_READ_CLOUD_WRITE
            and self.client is None
        ):
            return (
                self.data
                if self.data is not None
                else TngAirData({}, {}, {}, {})
            )

        try:
            snapshots = await self._async_with_reauth(self._fetch_snapshots)
        except TngAirAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except TngAirError as err:
            if (
                self.connection_mode == MODE_LOCAL_READ_CLOUD_WRITE
                and self.data
                and self.data.snapshots
            ):
                _LOGGER.warning(
                    "Transient cloud read failed in local_read_cloud_write mode (%s); keeping local data",
                    err,
                )
                return self.data
            raise UpdateFailed(str(err)) from err

        return await self._collect(snapshots)

    async def _collect(
        self, snapshots: dict[str, HeatPumpSnapshot]
    ) -> TngAirData:
        """Assemble the full cloud dataset in parallel; sub-fetch failures degrade gracefully."""
        assert self.client is not None
        client = self.client

        thermostat_ids = [
            tid
            for snap in snapshots.values()
            if (tid := snap.raw.get("ThermostatId"))
        ]
        hp_hashes = list(snapshots.keys())

        thermostat_tasks = [
            self._async_with_reauth(
                lambda tid=tid: client.async_get_thermostat(tid)
            )
            for tid in thermostat_ids
        ]
        basic_tasks = [
            self._async_with_reauth(
                lambda hp_hash=hp_hash: client.async_get_basic_settings(hp_hash)
            )
            for hp_hash in hp_hashes
        ]

        results = await asyncio.gather(
            *thermostat_tasks, *basic_tasks, return_exceptions=True
        )
        t_count = len(thermostat_ids)
        thermostat_results = results[:t_count]
        basic_results = results[t_count:]

        thermostats: dict[int, ThermostatSettings] = {}
        for tid, res in zip(thermostat_ids, thermostat_results):
            if isinstance(res, Exception):
                _LOGGER.debug("thermostat %s unavailable: %s", tid, res)
            else:
                thermostats[tid] = res

        for hp_hash, snap in snapshots.items():
            meta = self._known_pumps.setdefault(hp_hash, {})
            if meta.get("description") != snap.description:
                meta["description"] = snap.description
                self._local_dirty = True
            tid = snap.raw.get("ThermostatId")
            if tid and meta.get("thermostat_id") != tid:
                meta["thermostat_id"] = tid
                self._local_dirty = True

        basic_settings: dict[str, BasicSettings] = {}
        for hp_hash, res in zip(hp_hashes, basic_results):
            if isinstance(res, Exception):
                _LOGGER.debug("basic settings for %s unavailable: %s", hp_hash, res)
            else:
                basic_settings[hp_hash] = res
                if res.mac:
                    mac_u = res.mac.upper()
                    if self._mac_to_hash.get(mac_u) != hp_hash:
                        self._mac_to_hash[mac_u] = hp_hash
                        self._local_dirty = True
                    meta = self._known_pumps.setdefault(hp_hash, {})
                    if meta.get("mac") != mac_u:
                        meta["mac"] = mac_u
                        self._local_dirty = True

        if self._local_dirty:
            await self._async_save_local_state(force=True)

        existing_local: dict[str, LocalTelemetry] = {}
        if self.is_local_mode and self.data is not None:
            existing_local = dict(self.data.local_telemetry)
            for hp_hash, snap in snapshots.items():
                if hp_hash not in existing_local or hp_hash not in self.data.snapshots:
                    continue
                local_snap = self.data.snapshots[hp_hash]
                local_tel = existing_local[hp_hash]
                local_is_newer = local_snap.last_data is not None and (
                    snap.last_data is None or local_snap.last_data >= snap.last_data
                )
                if local_is_newer or snap.current_heating_water_temp is None:
                    snap.air_temperature = local_snap.air_temperature
                    snap.room_temperature = local_snap.room_temperature
                    snap.current_heating_water_temp = local_tel.op_temp_1
                    snap.current_boiler_temp = local_snap.current_boiler_temp
                    snap.current_accumulation_temp = local_snap.current_accumulation_temp
                    snap.last_data = local_snap.last_data

        now_mono = time.monotonic()
        for hp_hash in list(self._cloud_write_pending):
            if (now_mono - self._cloud_write_pending[hp_hash]) >= _CLOUD_WRITE_PENDING_TTL_S:
                self._cloud_write_pending.pop(hp_hash, None)
                continue
            if hp_hash in basic_settings:
                basic_settings[hp_hash].pending = True
            snap = snapshots.get(hp_hash)
            tid = snap.raw.get("ThermostatId") if snap else None
            if tid and tid in thermostats:
                thermostats[tid].settings_pending = True

        return TngAirData(
            snapshots=snapshots,
            thermostats=thermostats,
            basic_settings=basic_settings,
            local_telemetry=existing_local,
        )

    async def _fetch_snapshots(self) -> dict[str, HeatPumpSnapshot]:
        """Return live snapshots keyed by hash."""
        assert self.client is not None
        snapshots = await self.client.async_get_snapshots()
        return {snap.hash: snap for snap in snapshots}

    # --- Serialized fresh read-modify-write / local queue helpers ---------

    def _mark_local_pending(self, hp_hash: str) -> None:
        """Mark pending flags immediately in current TngAirData for responsive UI."""
        if not self.data:
            return
        basic = self.data.basic_settings.get(hp_hash)
        if basic is not None:
            basic.pending = True
        snap = self.data.snapshots.get(hp_hash)
        tid = snap.raw.get("ThermostatId") if snap else None
        thermostat = self.data.thermostats.get(tid) if tid else None
        if thermostat is not None:
            thermostat.settings_pending = True

    async def async_update_basic_settings(
        self, hp_hash: str, *, force: bool = False, **overrides: Any
    ) -> None:
        """Update basic settings via cloud RMW or local command queue."""
        if self.uses_local_writes:
            async with self._lock_for(hp_hash):
                if hp_hash in self._pending_local and not force:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="settings_pending",
                    )
                cmd = LocalCommand(
                    heating_on=overrides.get("heating_on"),
                    heating_mode=overrides.get("heating_mode"),
                    heating_boost=overrides.get("heating_boost"),
                    heating_temp_const=overrides.get("heating_temp_const"),
                    boiler_on=overrides.get("boiler_on"),
                    boiler_boost=overrides.get("boiler_boost"),
                    boiler_temp=overrides.get("boiler_temp"),
                    pool_temp=overrides.get("pool_temp"),
                    equitherm_p20=overrides.get("equitherm_p20"),
                    equitherm_p10=overrides.get("equitherm_p10"),
                    equitherm_p0=overrides.get("equitherm_p0"),
                    equitherm_m10=overrides.get("equitherm_m10"),
                    equitherm_m20=overrides.get("equitherm_m20"),
                )
                if cmd.is_empty:
                    return
                self._pending_local[hp_hash] = PendingLocalCommand(command=cmd)
                self._mark_local_pending(hp_hash)
                _LOGGER.info(
                    "Queued local command for %s: %s",
                    hp_hash,
                    _format_local_command(cmd),
                )
            self.async_update_listeners()
            return

        if self.client is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": "Missing cloud credentials"},
            )
        client = self.client

        async with self._lock_for(hp_hash):
            try:
                fresh = await self._async_with_reauth(
                    lambda: client.async_get_basic_settings(hp_hash)
                )
                await self._async_with_reauth(
                    lambda: client.async_set_basic_settings(
                        fresh, force=force, **overrides
                    )
                )
            except TngAirPendingError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="settings_pending",
                ) from err
            except TngAirError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="write_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
        if self.connection_mode == MODE_LOCAL_READ_CLOUD_WRITE:
            self._cloud_write_pending[hp_hash] = time.monotonic()
            self._mark_local_pending(hp_hash)
        await self.async_request_refresh()

    async def async_update_thermostat(
        self,
        hp_hash: str,
        thermostat_id: int,
        *,
        force: bool = False,
        **overrides: Any,
    ) -> None:
        """Update thermostat settings via cloud RMW or local command queue."""
        if self.uses_local_writes:
            async with self._lock_for(hp_hash):
                if hp_hash in self._pending_local and not force:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="settings_pending",
                    )
                cmd = LocalCommand(
                    day_temperature=overrides.get("day_temperature"),
                    night_temperature=overrides.get("night_temperature"),
                    day_night_enabled=overrides.get("day_night_enabled"),
                )
                if cmd.is_empty:
                    return
                self._pending_local[hp_hash] = PendingLocalCommand(command=cmd)
                self._mark_local_pending(hp_hash)
                _LOGGER.info(
                    "Queued local command for %s: %s",
                    hp_hash,
                    _format_local_command(cmd),
                )
            self.async_update_listeners()
            return

        if self.client is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": "Missing cloud credentials"},
            )
        client = self.client

        async with self._lock_for(hp_hash):
            try:
                fresh = await self._async_with_reauth(
                    lambda: client.async_get_thermostat(thermostat_id)
                )
                await self._async_with_reauth(
                    lambda: client.async_set_thermostat(
                        fresh, force=force, **overrides
                    )
                )
            except TngAirPendingError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="settings_pending",
                ) from err
            except TngAirError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="write_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
        if self.connection_mode == MODE_LOCAL_READ_CLOUD_WRITE:
            self._cloud_write_pending[hp_hash] = time.monotonic()
            self._mark_local_pending(hp_hash)
        await self.async_request_refresh()

    # --- Vacation mode -----------------------------------------------------

    async def async_set_vacation_temp(self, hp_hash: str, temp: float) -> None:
        """Update the Vacation target temperature; apply immediately if active."""
        state = self.get_vacation_state(hp_hash)
        state.vacation_temp = temp
        await self._async_save_vacation_state()

        if state.active:
            snap = self.data.snapshots.get(hp_hash) if self.data else None
            thermostat_id = snap.raw.get("ThermostatId") if snap else None
            if thermostat_id:
                await self.async_update_thermostat(
                    hp_hash,
                    thermostat_id,
                    day_temperature=temp,
                    night_temperature=temp,
                    day_night_enabled=False,
                )
                return
        self.async_update_listeners()

    async def async_set_vacation_boiler_off(
        self, hp_hash: str, enabled: bool
    ) -> None:
        """Configure whether Vacation mode also turns off the boiler."""
        state = self.get_vacation_state(hp_hash)
        state.turn_off_boiler = enabled
        await self._async_save_vacation_state()
        self.async_update_listeners()

    async def async_set_vacation_mode(
        self,
        hp_hash: str,
        enable: bool,
        *,
        override_day_night_enabled: bool | None = None,
        override_heating_boost: bool | None = None,
    ) -> None:
        """Activate or deactivate Vacation mode, saving/restoring prior settings."""
        if self.uses_local_writes:
            await self._async_set_vacation_mode_local(
                hp_hash,
                enable,
                override_day_night_enabled=override_day_night_enabled,
                override_heating_boost=override_heating_boost,
            )
            return

        if self.client is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": "Missing cloud credentials"},
            )
        client = self.client

        async with self._lock_for(hp_hash):
            state = self.get_vacation_state(hp_hash)
            if enable == state.active:
                return

            snap = self.data.snapshots.get(hp_hash) if self.data else None
            thermostat_id = snap.raw.get("ThermostatId") if snap else None
            need_basic = (
                state.turn_off_boiler
                if enable
                else (state.saved_boiler_on is True)
                or (override_heating_boost is not None)
            )

            try:
                fresh_thermostat: ThermostatSettings | None = None
                fresh_basic: BasicSettings | None = None

                if thermostat_id:
                    fresh_thermostat = await self._async_with_reauth(
                        lambda: client.async_get_thermostat(thermostat_id)
                    )
                if need_basic:
                    fresh_basic = await self._async_with_reauth(
                        lambda: client.async_get_basic_settings(hp_hash)
                    )

                # Pre-check pending flags on both targets before issuing any write.
                if (fresh_thermostat and fresh_thermostat.settings_pending) or (
                    fresh_basic and fresh_basic.pending
                ):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="settings_pending",
                    )

                if enable:
                    if fresh_thermostat is not None and state.saved_day_temp is None:
                        state.saved_day_temp = fresh_thermostat.day_temperature
                        state.saved_night_temp = fresh_thermostat.night_temperature
                        state.saved_day_night_enabled = (
                            fresh_thermostat.day_night_enabled
                        )
                    if fresh_basic is not None and state.saved_boiler_on is None:
                        state.saved_boiler_on = fresh_basic.boiler_on

                    if fresh_thermostat is not None:
                        await self._async_with_reauth(
                            lambda: client.async_set_thermostat(
                                fresh_thermostat,
                                day_temperature=state.vacation_temp,
                                night_temperature=state.vacation_temp,
                                day_night_enabled=False,
                            )
                        )
                        await self._async_save_vacation_state()

                    if (
                        state.turn_off_boiler
                        and fresh_basic is not None
                        and fresh_basic.boiler_on
                    ):
                        await self._async_with_reauth(
                            lambda: client.async_set_basic_settings(
                                fresh_basic, boiler_on=False
                            )
                        )

                    state.active = True
                else:
                    if fresh_thermostat is not None and (
                        state.saved_day_temp is not None
                        or override_day_night_enabled is not None
                    ):
                        target_day_night = (
                            override_day_night_enabled
                            if override_day_night_enabled is not None
                            else state.saved_day_night_enabled
                        )
                        await self._async_with_reauth(
                            lambda: client.async_set_thermostat(
                                fresh_thermostat,
                                day_temperature=state.saved_day_temp,
                                night_temperature=state.saved_night_temp,
                                day_night_enabled=target_day_night,
                            )
                        )

                    basic_overrides: dict[str, Any] = {}
                    if (
                        state.saved_boiler_on is True
                        and fresh_basic is not None
                        and not fresh_basic.boiler_on
                    ):
                        basic_overrides["boiler_on"] = True
                    if override_heating_boost is not None:
                        basic_overrides["heating_boost"] = override_heating_boost

                    if basic_overrides and fresh_basic is not None:
                        await self._async_with_reauth(
                            lambda: client.async_set_basic_settings(
                                fresh_basic, **basic_overrides
                            )
                        )

                    state.active = False
                    state.saved_day_temp = None
                    state.saved_night_temp = None
                    state.saved_day_night_enabled = None
                    state.saved_boiler_on = None

                await self._async_save_vacation_state()
            except TngAirPendingError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="settings_pending",
                ) from err
            except TngAirError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="write_failed",
                    translation_placeholders={"error": str(err)},
                ) from err

        if self.connection_mode == MODE_LOCAL_READ_CLOUD_WRITE:
            self._cloud_write_pending[hp_hash] = time.monotonic()
            self._mark_local_pending(hp_hash)
        await self.async_request_refresh()

    async def _async_set_vacation_mode_local(
        self,
        hp_hash: str,
        enable: bool,
        *,
        override_day_night_enabled: bool | None = None,
        override_heating_boost: bool | None = None,
    ) -> None:
        """Activate/deactivate Vacation mode in local/hybrid mode in one atomic frame."""
        async with self._lock_for(hp_hash):
            state = self.get_vacation_state(hp_hash)
            if enable == state.active:
                return
            if hp_hash in self._pending_local:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="settings_pending",
                )

            snap = self.data.snapshots.get(hp_hash) if self.data else None
            tid = snap.raw.get("ThermostatId") if snap else None
            thermostat = self.data.thermostats.get(tid) if (self.data and tid) else None
            basic = self.data.basic_settings.get(hp_hash) if self.data else None

            if enable:
                if thermostat is not None and state.saved_day_temp is None:
                    state.saved_day_temp = thermostat.day_temperature
                    state.saved_night_temp = thermostat.night_temperature
                    state.saved_day_night_enabled = thermostat.day_night_enabled
                if basic is not None and state.saved_boiler_on is None:
                    state.saved_boiler_on = basic.boiler_on

                boiler_off = (
                    False
                    if (state.turn_off_boiler and basic is not None and basic.boiler_on)
                    else None
                )
                cmd = LocalCommand(
                    day_temperature=state.vacation_temp,
                    night_temperature=state.vacation_temp,
                    day_night_enabled=False,
                    boiler_on=boiler_off,
                )
                state.active = True
            else:
                target_day_night = (
                    override_day_night_enabled
                    if override_day_night_enabled is not None
                    else state.saved_day_night_enabled
                )
                boiler_restore = (
                    True
                    if (
                        state.saved_boiler_on is True
                        and basic is not None
                        and not basic.boiler_on
                    )
                    else None
                )
                cmd = LocalCommand(
                    day_temperature=state.saved_day_temp,
                    night_temperature=state.saved_night_temp,
                    day_night_enabled=target_day_night,
                    boiler_on=boiler_restore,
                    heating_boost=override_heating_boost,
                )
                state.active = False
                state.saved_day_temp = None
                state.saved_night_temp = None
                state.saved_day_night_enabled = None
                state.saved_boiler_on = None

            if not cmd.is_empty:
                self._pending_local[hp_hash] = PendingLocalCommand(command=cmd)
                self._mark_local_pending(hp_hash)
                _LOGGER.info(
                    "Queued local command for %s: %s",
                    hp_hash,
                    _format_local_command(cmd),
                )
            await self._async_save_vacation_state()

        self.async_update_listeners()
