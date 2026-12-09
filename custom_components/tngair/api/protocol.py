"""Pure-stdlib binary protocol codec for TnG-Air heat pumps (HE1100Si / tngsmart.cz).

No third-party imports live here so ``tools/test_offline.py`` can exercise this
module directly on a bare ``python3`` interpreter.
"""

from __future__ import annotations

import random
import struct
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .models import BasicSettings, HeatPumpSnapshot, ThermostatSettings

FRAME_LEN = 130
PLAIN_LEN = 128
MAGIC_BYTE = 0xAA
KEY_XOR_SALT = 0xB2

# Bit permutation & byte index permutation of the 130-byte wire frame.
BM: dict[int, int] = {0: 5, 1: 3, 2: 4, 3: 1, 4: 7, 5: 6, 6: 2, 7: 0}
PERM: tuple[int, ...] = (6, 3, 0, 1, 2, 4, 5)
MASK = 0x1C

P2W: list[int] = [
    sum(((p >> ib) & 1) << ob for ib, ob in enumerate(PERM)) ^ MASK
    for p in range(PLAIN_LEN)
]

# Byte bitmasks & handshake constants.
STATUS_BIT_BOILER_ACTIVE = 0x02

HEAT_BIT_ON = 0x01
HEAT_BIT_EQUITHERM = 0x02
HEAT_BIT_BOOST_REQ = 0x10
HEAT_BITS_BOOST_WRITE = 0x30
HEAT_BIT_STATUS = 0x80

BOILER_BIT_ON = 0x01
BOILER_BIT_SENSOR = 0x02
BOILER_BIT_BOOST = 0x04

HANDSHAKE_IDLE = 0
HANDSHAKE_CONFIRMED = 1
HANDSHAKE_WRITE = 2

THERMOSTAT_MODE_MANUAL = 1
THERMOSTAT_MODE_SCHEDULE = 2

_CURVE_ORDER = ("P20", "P10", "P0", "M10", "M20")


def perm_b(x: int) -> int:
    """Apply the intra-byte bit permutation."""
    return sum(((x >> ib) & 1) << ob for ib, ob in BM.items())


def unperm_b(x: int) -> int:
    """Invert the intra-byte bit permutation."""
    return sum(((x >> ob) & 1) << ib for ib, ob in BM.items())


PERM_AA = perm_b(MAGIC_BYTE)


def crc16_modbus(data: bytes, init: int = 0xC4FD) -> int:
    """Compute CRC-16-MODBUS (poly 0xA001, custom init 0xC4FD) over plaintext."""
    crc = init
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if (crc & 1) else (crc >> 1)
    return crc


def decode_frame(raw: bytes) -> tuple[bytes, int]:
    """Decode a 130-byte wire frame into ``(plain[0..127], k)`` and verify CRC."""
    if len(raw) != FRAME_LEN:
        raise ValueError(f"Expected {FRAME_LEN} bytes, got {len(raw)}")
    crc_got = (raw[129] << 8) | raw[128]
    # Fast path: derive XOR key k from plain[0] == 0xAA (wire index P2W[0] == 28).
    k = raw[P2W[0]] ^ PERM_AA
    wp = bytes(unperm_b(x ^ k) for x in raw[:PLAIN_LEN])
    plain = bytes(wp[P2W[i]] for i in range(PLAIN_LEN))
    if crc16_modbus(plain) == crc_got:
        return plain, k
    # Fallback: brute-force k against CRC in case another firmware alters plain[0].
    for cand_k in range(256):
        wp = bytes(unperm_b(x ^ cand_k) for x in raw[:PLAIN_LEN])
        plain = bytes(wp[P2W[i]] for i in range(PLAIN_LEN))
        if crc16_modbus(plain) == crc_got:
            return plain, cand_k
    raise ValueError(f"CRC mismatch (wire crc={crc_got:#06x})")


def derive_key_salt(raw: bytes, k: int) -> int:
    """Derive the XOR key salt from a decoded 130B wire frame (0xB2 on HE1100Si)."""
    return unperm_b(k) ^ raw[128] ^ raw[129]


def derive_wire_key(crc: int, salt: int = KEY_XOR_SALT) -> int:
    """Derive the exact 1-byte wire XOR key expected by the heat pump from CRC."""
    return perm_b((crc & 0xFF) ^ ((crc >> 8) & 0xFF) ^ salt)


def encode_frame(
    plain: bytes,
    k: int | None = None,
    *,
    key_salt: int = KEY_XOR_SALT,
) -> bytes:
    """Encode 128 plaintext bytes into a 130-byte wire frame with CRC.

    When ``k`` is omitted, derives the exact key expected by the heat pump from
    the frame's CRC: ``k = perm_b((crc & 0xFF) ^ (crc >> 8) ^ key_salt)``.
    """
    if len(plain) != PLAIN_LEN:
        raise ValueError(f"Expected {PLAIN_LEN} bytes, got {len(plain)}")
    crc = crc16_modbus(plain)
    if k is None:
        k = derive_wire_key(crc, key_salt)
    wire = bytearray(FRAME_LEN)
    for p_idx, val in enumerate(plain):
        wire[P2W[p_idx]] = perm_b(val) ^ k
    wire[128] = crc & 0xFF
    wire[129] = (crc >> 8) & 0xFF
    return bytes(wire)


@dataclass
class LocalTelemetry:
    """Decoded fields from a 128-byte plaintext heat pump frame."""

    magic: int
    status_byte: int
    boiler_demand: bool
    op_temp_1: float
    op_temp_2: float
    op_temp_3: float
    op_temp_4: float
    air_temperature: float
    boiler_temperature: float
    accumulation_temperature: float
    room_temperature: float
    heat_byte: int
    heating_on: bool
    mode_equitherm: bool
    heating_boost: bool
    heating_temp_const: int
    active_equitherm_curve: dict[str, int]
    custom_equitherm_curve: dict[str, int]
    boiler_byte: int
    boiler_on: bool
    boiler_sensor: bool
    boiler_boost: bool
    boiler_temp: int
    pool_temp: int
    compressor_freq: int
    handshake_flag: int
    thermostat_mode: int
    day_temperature: float
    night_temperature: float
    day_of_week: int
    hour: int
    minute: int
    uptime_minutes: int

    def to_snapshot(
        self,
        hp_hash: str,
        *,
        description: str = "TnG-Air",
        thermostat_id: int = 1,
        last_data: datetime | None = None,
    ) -> HeatPumpSnapshot:
        """Build a ``HeatPumpSnapshot`` compatible with existing HA entities."""
        raw_curve = (
            self.active_equitherm_curve
            if any(self.active_equitherm_curve.values())
            else self.custom_equitherm_curve
        )
        curve = {k: float(v) for k, v in raw_curve.items()}
        return HeatPumpSnapshot(
            hash=hp_hash,
            heat_pump_id=0,
            description=description,
            thermostat_description="smart",
            air_temperature=self.air_temperature,
            room_temperature=self.room_temperature,
            current_heating_water_temp=self.op_temp_1,
            current_boiler_temp=self.boiler_temperature,
            current_accumulation_temp=self.accumulation_temperature,
            heating_on=self.heating_on,
            boiler_on=self.boiler_on,
            mode_equitherm=self.mode_equitherm,
            equitherm_curve=curve,
            last_data=last_data,
            no_data=False,
            raw={"ThermostatId": thermostat_id, "LocalMode": True},
        )

    def to_thermostat(
        self,
        hp_hash: str,
        *,
        thermostat_id: int = 1,
        pending: bool = False,
        existing_weekly: list[list[bool]] | None = None,
    ) -> ThermostatSettings:
        """Build a ``ThermostatSettings`` compatible with existing HA entities."""
        weekly = (
            existing_weekly
            if existing_weekly is not None
            else [[False] * 24 for _ in range(7)]
        )
        return ThermostatSettings(
            thermostat_id=thermostat_id,
            heat_pump_hash=hp_hash,
            description="smart",
            current_temperature=self.room_temperature,
            day_temperature=self.day_temperature,
            night_temperature=self.night_temperature,
            day_night_enabled=(self.thermostat_mode == THERMOSTAT_MODE_SCHEDULE),
            weekly=weekly,
            settings_pending=pending,
            raw={"LocalMode": True},
        )

    def to_basic_settings(
        self,
        hp_hash: str,
        *,
        mac: str,
        pending: bool = False,
        default_pool_temp: int = 37,
        existing_basic: BasicSettings | None = None,
    ) -> BasicSettings:
        """Build a ``BasicSettings`` compatible with existing HA entities."""
        curve = self.custom_equitherm_curve or self.active_equitherm_curve
        prev_body = existing_basic.body if existing_basic else {}
        prev_heat = prev_body.get("HeatSet") or {}
        prev_ext = prev_heat.get("ExtendedHeatSet") or {
            "Regulation": 3,
            "LeadingThermostat": 1,
        }
        prev_pool = prev_body.get("PoolSet") or {"Pool": False, "Boost": False}
        effective_mac = (
            existing_basic.mac if existing_basic and existing_basic.mac else mac
        )
        body: dict[str, Any] = {
            "HeatSet": {
                "Heat": self.heating_on,
                "HeatingMode": 1 if self.mode_equitherm else 0,
                "EquitCurve": prev_heat.get("EquitCurve", 6),
                "Boost": self.heating_boost,
                "EmergencyMode": bool(prev_heat.get("EmergencyMode", False)),
                "ExtendedHeatSet": dict(prev_ext),
            },
            "HeatTemp_Const": self.heating_temp_const,
            "HeatTempEqCustom_P20": curve.get("P20", 26),
            "HeatTempEqCustom_P10": curve.get("P10", 31),
            "HeatTempEqCustom_P0": curve.get("P0", 34),
            "HeatTempEqCustom_M10": curve.get("M10", 37),
            "HeatTempEqCustom_M20": curve.get("M20", 39),
            "BoilerSet": {
                "Boiler": self.boiler_on,
                "Boost": self.boiler_boost,
                "Sensor": self.boiler_sensor,
            },
            "BoilerTemp": self.boiler_temp,
            "PoolSet": dict(prev_pool),
            "PoolTemp": self.pool_temp or default_pool_temp,
            "AccSecure": bool(prev_body.get("AccSecure", True)),
        }
        return BasicSettings(
            heat_pump_hash=hp_hash,
            mac=effective_mac,
            body=body,
            pending=pending,
        )


def decode_telemetry(plain: bytes) -> LocalTelemetry:
    """Decode a 128-byte plaintext payload into ``LocalTelemetry``."""
    if len(plain) != PLAIN_LEN:
        raise ValueError(f"Expected {PLAIN_LEN} plaintext bytes, got {len(plain)}")

    def _s16(offset: int) -> float:
        return struct.unpack_from("<h", plain, offset)[0] / 10.0

    def _u16(offset: int) -> int:
        return struct.unpack_from("<H", plain, offset)[0]

    b3 = plain[3]
    b23 = plain[23]
    b31 = plain[31]

    active_curve = {k: plain[26 + idx] for idx, k in enumerate(_CURVE_ORDER)}
    custom_curve = {k: plain[79 + idx] for idx, k in enumerate(_CURVE_ORDER)}

    return LocalTelemetry(
        magic=plain[0],
        status_byte=b3,
        boiler_demand=bool(b3 & STATUS_BIT_BOILER_ACTIVE),
        op_temp_1=_s16(7),
        op_temp_2=_s16(9),
        op_temp_3=_s16(11),
        op_temp_4=_s16(13),
        air_temperature=_s16(15),
        boiler_temperature=_s16(17),
        accumulation_temperature=_s16(19),
        room_temperature=_s16(21),
        heat_byte=b23,
        heating_on=bool(b23 & HEAT_BIT_ON),
        mode_equitherm=bool(b23 & HEAT_BIT_EQUITHERM),
        heating_boost=bool(b23 & HEAT_BIT_BOOST_REQ),
        heating_temp_const=plain[25],
        active_equitherm_curve=active_curve,
        custom_equitherm_curve=custom_curve,
        boiler_byte=b31,
        boiler_on=bool(b31 & BOILER_BIT_ON),
        boiler_sensor=bool(b31 & BOILER_BIT_SENSOR),
        boiler_boost=bool(b31 & BOILER_BIT_BOOST),
        boiler_temp=plain[33],
        pool_temp=plain[35],
        compressor_freq=plain[37],
        handshake_flag=plain[48],
        thermostat_mode=plain[49],
        day_temperature=_u16(50) / 10.0,
        night_temperature=_u16(52) / 10.0,
        day_of_week=plain[123],
        hour=plain[124],
        minute=plain[125],
        uptime_minutes=_u16(126),
    )


@dataclass
class LocalCommand:
    """Pending local control overrides to inject into the next pump response."""

    day_temperature: float | None = None
    night_temperature: float | None = None
    day_night_enabled: bool | None = None

    heating_on: bool | None = None
    heating_mode: int | None = None
    heating_boost: bool | None = None
    heating_temp_const: int | None = None
    boiler_on: bool | None = None
    boiler_boost: bool | None = None
    boiler_temp: int | None = None
    pool_temp: int | None = None
    equitherm_p20: int | None = None
    equitherm_p10: int | None = None
    equitherm_p0: int | None = None
    equitherm_m10: int | None = None
    equitherm_m20: int | None = None

    @property
    def has_thermostat_changes(self) -> bool:
        """True if any thermostat setpoint or schedule mode field is set."""
        return any(
            val is not None
            for val in (
                self.day_temperature,
                self.night_temperature,
                self.day_night_enabled,
            )
        )

    @property
    def has_basic_changes(self) -> bool:
        """True if any heat-pump configuration field is set."""
        return any(
            val is not None
            for val in (
                self.heating_on,
                self.heating_mode,
                self.heating_boost,
                self.heating_temp_const,
                self.boiler_on,
                self.boiler_boost,
                self.boiler_temp,
                self.pool_temp,
                self.equitherm_p20,
                self.equitherm_p10,
                self.equitherm_p0,
                self.equitherm_m10,
                self.equitherm_m20,
            )
        )

    @property
    def is_empty(self) -> bool:
        """True when no overrides are present."""
        return not self.has_thermostat_changes and not self.has_basic_changes


def build_response_plain(
    req_plain: bytes,
    now_local: datetime,
    command: LocalCommand | None = None,
    *,
    default_pool_temp: int = 37,
) -> bytes:
    """Build the 128-byte response plaintext for an incoming pump request."""
    if len(req_plain) != PLAIN_LEN:
        raise ValueError(f"Expected {PLAIN_LEN} plaintext bytes, got {len(req_plain)}")

    rsp = bytearray(req_plain)
    # .NET DayOfWeek + 1: Sun=1, Mon=2, ..., Sat=7; Python weekday(): Mon=0..Sun=6.
    rsp[123] = ((now_local.weekday() + 1) % 7) + 1
    rsp[124] = now_local.hour
    rsp[125] = now_local.minute
    # Bytes 126..127 (uptime counter) remain preserved from req_plain.

    req_flag = req_plain[48]
    if req_flag == HANDSHAKE_CONFIRMED:
        rsp[48] = HANDSHAKE_IDLE
        return bytes(rsp)

    if req_flag == HANDSHAKE_IDLE and command is not None and not command.is_empty:
        rsp[48] = HANDSHAKE_WRITE

        if command.has_thermostat_changes:
            if command.day_night_enabled is not None:
                rsp[49] = (
                    THERMOSTAT_MODE_SCHEDULE
                    if command.day_night_enabled
                    else THERMOSTAT_MODE_MANUAL
                )
            if command.day_temperature is not None:
                struct.pack_into("<H", rsp, 50, round(command.day_temperature * 10))
            if command.night_temperature is not None:
                struct.pack_into("<H", rsp, 52, round(command.night_temperature * 10))

        if command.has_basic_changes:
            b23 = rsp[23] & 0x7F
            if command.heating_on is True:
                b23 |= HEAT_BIT_ON
            elif command.heating_on is False:
                b23 &= ~HEAT_BIT_ON
            if command.heating_mode is not None:
                if command.heating_mode:
                    b23 |= HEAT_BIT_EQUITHERM
                else:
                    b23 &= ~HEAT_BIT_EQUITHERM
            if command.heating_boost is True:
                b23 |= HEAT_BITS_BOOST_WRITE
            elif command.heating_boost is False:
                b23 &= ~HEAT_BITS_BOOST_WRITE
            rsp[23] = b23

            if command.heating_temp_const is not None:
                rsp[25] = int(command.heating_temp_const)

            rsp[26:31] = b"\x00\x00\x00\x00\x00"

            b31 = rsp[31]
            if command.boiler_on is False:
                b31 = BOILER_BIT_SENSOR
            elif command.boiler_on is True:
                b31 = (b31 | BOILER_BIT_ON | BOILER_BIT_SENSOR) & ~BOILER_BIT_BOOST
            if command.boiler_boost is True:
                b31 = BOILER_BIT_ON | BOILER_BIT_SENSOR | BOILER_BIT_BOOST
            elif command.boiler_boost is False:
                b31 &= ~BOILER_BIT_BOOST
            rsp[31] = b31

            if command.boiler_temp is not None:
                rsp[33] = int(command.boiler_temp)

            rsp[35] = (
                int(command.pool_temp)
                if command.pool_temp is not None
                else (rsp[35] or default_pool_temp)
            )

            for idx, val in (
                (79, command.equitherm_p20),
                (80, command.equitherm_p10),
                (81, command.equitherm_p0),
                (82, command.equitherm_m10),
                (83, command.equitherm_m20),
            ):
                if val is not None:
                    rsp[idx] = int(val)

    return bytes(rsp)


# --- Diagnostics: mutate a real (cloud) write frame ------------------------

MUTATION_NONE = "none"
MUTATION_REENCODE_SAME_KEY = "reencode_same_key"
MUTATION_NEW_KEY = "new_key"
MUTATION_TWEAK_VALUE = "tweak_value"
MUTATION_TWEAK_TIME = "tweak_time"
MUTATIONS = (
    MUTATION_NONE,
    MUTATION_REENCODE_SAME_KEY,
    MUTATION_NEW_KEY,
    MUTATION_TWEAK_VALUE,
    MUTATION_TWEAK_TIME,
)


def mutate_frame(raw: bytes, mutation: str) -> bytes:
    """Change exactly one aspect of a valid 130B frame (CRC is recomputed).

    Used to find out what the pump validates in a write frame it accepts
    from the cloud: the XOR key, the plaintext, or neither.
    """
    plain, k = decode_frame(raw)
    if mutation == MUTATION_REENCODE_SAME_KEY:
        return encode_frame(plain, k)
    if mutation == MUTATION_NEW_KEY:
        new_k = random.choice([c for c in range(256) if c != k])
        return encode_frame(plain, new_k)
    buf = bytearray(plain)
    if mutation == MUTATION_TWEAK_VALUE:
        day = struct.unpack_from("<H", buf, 50)[0]
        # +0.5 degC; step down instead if the field would overflow.
        struct.pack_into("<H", buf, 50, day + 5 if day <= 0xFFFF - 5 else day - 5)
        return encode_frame(bytes(buf), k)
    if mutation == MUTATION_TWEAK_TIME:
        # +1 minute; at :59 step back instead of wrapping (which would be -59 min).
        buf[125] = buf[125] + 1 if buf[125] < 59 else 58
        return encode_frame(bytes(buf), k)
    raise ValueError(f"Unknown mutation {mutation!r}")
