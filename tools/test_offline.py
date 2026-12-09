#!/usr/bin/env python3
"""Offline check: run the real captured payloads through the parsers.

No network, no credentials -- proves the decoders match what the portal
actually sent in the HAR capture.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# Load api/models.py and api/protocol.py directly, bypassing the package
# __init__ (which pulls in aiohttp). This keeps the offline test runnable
# on a bare python3.
import importlib.util  # noqa: E402
import types  # noqa: E402

_api_dir = Path(__file__).resolve().parent.parent / "custom_components" / "tngair" / "api"
_pkg = types.ModuleType("tngair_api")
_pkg.__path__ = [str(_api_dir)]
sys.modules[_pkg.__name__] = _pkg

_models_spec = importlib.util.spec_from_file_location(
    "tngair_api.models", _api_dir / "models.py"
)
models = importlib.util.module_from_spec(_models_spec)
sys.modules[_models_spec.name] = models  # dataclasses needs the module registered
_models_spec.loader.exec_module(models)

_proto_spec = importlib.util.spec_from_file_location(
    "tngair_api.protocol", _api_dir / "protocol.py"
)
protocol = importlib.util.module_from_spec(_proto_spec)
sys.modules[_proto_spec.name] = protocol
_proto_spec.loader.exec_module(protocol)

SERIES_KEYS = models.SERIES_KEYS
SNAPSHOT_RE = models.SNAPSHOT_RE
HeatPumpSnapshot = models.HeatPumpSnapshot
ThermostatSettings = models.ThermostatSettings
UserIdentity = models.UserIdentity
BasicSettings = models.BasicSettings
interpolate_equitherm = models.interpolate_equitherm

decode_frame = protocol.decode_frame
encode_frame = protocol.encode_frame
decode_telemetry = protocol.decode_telemetry
build_response_plain = protocol.build_response_plain
LocalCommand = protocol.LocalCommand

# The inline snapshot exactly as rendered on the CrossRoad page.
CROSSROAD_JS = '''
var HpAndThermostatData = [{"HeatPumpId":2376,"HeatPumpHash":"A7F43739CD988509DCA867E2B3FA4567B754E2CE8181F0FC3F781C2E8E36EDE1","HeatPumpDescription":"HE 1000si","AirTemperature":13.8,"ThermostatId":2196,"ThermostatDescription":"smart","RoomTemperature":22.8,"AccessValidTimeout":false,"NoDataAvailable":false,"NoData24hours":false,"LastReceivedData":"/Date(1787767706000)/","HeatingOn":false,"ModeEquit":false,"P20":26,"P10":31,"P0":34,"M10":37,"M20":39,"CurrentHeatingWaterTemp":35,"BoilerOn":true,"CurrentBoilerTemp":49.3,"CurrentAccumulationTemp":24.2}];
'''

# One real /api/HeatPumpData response body.
SERIES_JSON = '{"First":[],"Second":[{"time":"2026-08-26T18:07:25Z","t":139,"tw":257,"tb":493,"tt":228},{"time":"2026-08-26T18:08:26Z","t":138,"tw":258,"tb":493,"tt":228}]}'

failures = 0


def check(label: str, got, expected) -> None:
    global failures
    ok = got == expected
    print(f"  [{'OK ' if ok else 'FAIL'}] {label}: {got!r}")
    if not ok:
        print(f"        expected {expected!r}")
        failures += 1


def main() -> None:
    print("snapshot parsing:")
    match = SNAPSHOT_RE.search(CROSSROAD_JS)
    assert match, "snapshot regex did not match"
    snap = HeatPumpSnapshot.from_json(json.loads(match.group(1))[0])
    check("description", snap.description, "HE 1000si")
    check("air_temperature", snap.air_temperature, 13.8)
    check("room_temperature", snap.room_temperature, 22.8)
    check("boiler_temp", snap.current_boiler_temp, 49.3)
    check("boiler_on", snap.boiler_on, True)
    check("heating_on", snap.heating_on, False)
    check("equitherm_curve", snap.equitherm_curve, {"P20": 26, "P10": 31, "P0": 34, "M10": 37, "M20": 39})
    check("last_data ISO", snap.last_data.isoformat(), "2026-08-26T18:08:26+00:00")

    print("\nseries decoding (tenths -> °C):")
    series = json.loads(SERIES_JSON)
    latest = series["Second"][-1]
    decoded = {SERIES_KEYS[k]: v / 10 for k, v in latest.items() if k != "time"}
    check("outside_air", decoded["outside_air"], 13.8)
    check("output_water", decoded["output_water"], 25.8)
    check("boiler", decoded["boiler"], 49.3)
    check("room", decoded["room"], 22.8)

    print("\nthermostat parse + write-body (proti reálnému POST z HARu):")
    thermostat_json = {
        "ThermostatId": 2196,
        "HeatPumpHash": "A7F4",
        "Description": "smart",
        "LastSettingsNotConfirmed": False,
        "Data": {"Temperature": 22.9},
        "Settings": {
            "DayTemperature": {"FloatValue": 22.5, "ByteArray": [225, 0]},
            "NightTemperature": {"FloatValue": 23, "ByteArray": [230, 0]},
            "DayNightEnabled": False,
            "DayNightSettings": {"Settings": [
                {"Hours": [False]*7 + [True]*13 + [False]*4} for _ in range(7)
            ]},
        },
    }
    ts = ThermostatSettings.from_json(thermostat_json)
    check("current_temperature", ts.current_temperature, 22.9)
    check("day_temperature", ts.day_temperature, 22.5)
    check("night_temperature", ts.night_temperature, 23)
    check("day_night_enabled", ts.day_night_enabled, False)
    check("weekly shape", (len(ts.weekly), len(ts.weekly[0])), (7, 24))

    # Setting target 23 with schedule off -> both day+night become 23, schedule kept.
    body = ts.to_write_body(day_temperature=23, night_temperature=23)
    expected_hours = [False]*7 + [True]*13 + [False]*4
    check("body DayTemperature", body["DayTemperature"], 23)
    check("body NightTemperature", body["NightTemperature"], 23)
    check("body DayNightMode", body["DayNightMode"], False)
    check("body has 7 weekdays", sorted(k for k in body if k in models.WEEKDAYS), sorted(models.WEEKDAYS))
    check("body Monday preserved", body["Monday"], expected_hours)
    check("body Monday len", len(body["Monday"]), 24)

    print("\nuser identity parse:")
    page = 'x UserId = 2255; y UserName = "SobekM"; z UserIdHash = "B9B8AA760101E4";'
    ident = UserIdentity.from_html(page)
    check("user_id", ident.user_id, "2255")
    check("user_name", ident.user_name, "SobekM")
    check("user_id_hash", ident.user_id_hash, "B9B8AA760101E4")

    print("\nbasic settings write-body (round-trip proti reálnému POSTu z HARu):")
    # Přesné tělo zachycené při "zapni topení 37 °C".
    captured = {
        "HeatSet": {"Heat": True, "HeatingMode": 0, "EquitCurve": 6, "Boost": False,
                    "EmergencyMode": False,
                    "ExtendedHeatSet": {"Regulation": 3, "LeadingThermostat": 1}},
        "HeatTemp_Const": 37,
        "HeatTempEqCustom_P20": 26, "HeatTempEqCustom_P10": 31, "HeatTempEqCustom_P0": 34,
        "HeatTempEqCustom_M10": 37, "HeatTempEqCustom_M20": 39,
        "BoilerSet": {"Boiler": True, "Boost": False, "Sensor": True},
        "BoilerTemp": 51,
        "PoolSet": {"Pool": False, "Boost": False},
        "PoolTemp": 37,
        "AccSecure": True,
    }
    bs = BasicSettings.from_body("A7F4", "FCC23D3E9264", captured)
    # Bez override -> tělo musí být identické se zachyceným.
    check("body round-trip identical", bs.to_write_body(), captured)
    check("typed heating_on", bs.heating_on, True)
    check("typed heating_temp_const", bs.heating_temp_const, 37)
    check("typed boiler_temp", bs.boiler_temp, 51)

    # Surgická změna: vypnout topení -> změní se JEN HeatSet.Heat, nic jiného.
    off = bs.to_write_body(heating_on=False)
    check("override Heat=False", off["HeatSet"]["Heat"], False)
    check("override keeps EquitCurve", off["HeatSet"]["EquitCurve"], 6)
    check("override keeps HeatTemp_Const", off["HeatTemp_Const"], 37)
    check("override keeps BoilerTemp", off["BoilerTemp"], 51)
    check("original body untouched", bs.body["HeatSet"]["Heat"], True)

    # Změna teploty topné vody.
    warm = bs.to_write_body(heating_temp_const=40)
    check("override HeatTemp_Const=40", warm["HeatTemp_Const"], 40)
    check("override keeps Heat=True", warm["HeatSet"]["Heat"], True)

    print("\nbasic settings from_read_model (MyInstallations -> _v3 write body):")
    read_model = {
        "HeatPumpHash": "A7F4", "MacAddress": "FCC23D3E9264",
        "Settings": {
            "HeatSet": {"Heat": False, "HeatingMode": 0, "Boost": 0,
                        "EmergencyMode": False,
                        "ExtendedHeatSet": {"Regulation": 3, "LeadingThermostat": 1}},
            "EquitCurve": 6,
            "HeatTemp_Const": {"FloatValue": 42},
            "HeatTempCustom_P20": {"FloatValue": 26}, "HeatTempCustom_P10": {"FloatValue": 31},
            "HeatTempCustom_0": {"FloatValue": 34}, "HeatTempCustom_M10": {"FloatValue": 37},
            "HeatTempCustom_M20": {"FloatValue": 39},
            "BoilerSet": {"Boiler": True, "Sensor": True, "Boost": False},
            "BoilerTemp": {"FloatValue": 51},
            "PoolSet": {"Pool": False, "Boost": False},
            "PoolTemp": {"FloatValue": 37},
            "AccumulationSecure": True,
        },
    }
    bs2 = BasicSettings.from_read_model(read_model)
    check("read mac", bs2.mac, "FCC23D3E9264")
    check("read heating_on", bs2.heating_on, False)
    check("read heating_temp_const", bs2.heating_temp_const, 42)
    check("read boiler_temp", bs2.boiler_temp, 51)

    # Reproduce the captured "turn heating on, 37 C" POST exactly.
    produced = bs2.to_write_body(heating_on=True, heating_temp_const=37)
    check("reproduces captured POST", produced, captured)

    print("\npending (blokace zápisu dokud čerpadlo nepotvrdí):")
    pend_model = dict(read_model)
    pend_model["LastSettingsNotConfirmed"] = True
    bs_pend = BasicSettings.from_read_model(pend_model)
    check("read pending flag", bs_pend.pending, True)
    check("non-pending stays false", bs2.pending, False)

    print("\nextended BasicSettings properties + batch equitherm write:")
    check("typed equit_curve", bs.equit_curve, 6)
    check("typed heating_boost", bs.heating_boost, False)
    check("typed emergency_mode", bs.emergency_mode, False)
    check("typed boiler_boost", bs.boiler_boost, False)
    check("typed pool_boost", bs.pool_boost, False)
    check("typed acc_secure", bs.acc_secure, True)
    check(
        "typed equitherm_curve",
        bs.equitherm_curve,
        {"P20": 26, "P10": 31, "P0": 34, "M10": 37, "M20": 39},
    )
    batch = bs.to_write_body(
        heating_mode=1,
        equit_curve=6,
        heating_boost=True,
        boiler_boost=True,
        equitherm_p20=24,
        equitherm_p10=29,
        equitherm_p0=35,
        equitherm_m10=40,
        equitherm_m20=44,
    )
    check("batch heating_mode", batch["HeatSet"]["HeatingMode"], 1)
    check("batch equit_curve", batch["HeatSet"]["EquitCurve"], 6)
    check("batch heating_boost", batch["HeatSet"]["Boost"], True)
    check("batch boiler_boost", batch["BoilerSet"]["Boost"], True)
    check("batch P20", batch["HeatTempEqCustom_P20"], 24)
    check("batch P10", batch["HeatTempEqCustom_P10"], 29)
    check("batch P0", batch["HeatTempEqCustom_P0"], 35)
    check("batch M10", batch["HeatTempEqCustom_M10"], 40)
    check("batch M20", batch["HeatTempEqCustom_M20"], 44)
    check("batch keeps BoilerTemp", batch["BoilerTemp"], 51)
    check("batch keeps AccSecure", batch["AccSecure"], True)

    print("\nequitherm interpolation:")
    curve = {"P20": 26, "P10": 30, "P0": 34, "M10": 38, "M20": 42}
    check("exact P0", interpolate_equitherm(0.0, curve), 34.0)
    check("midpoint +5 C", interpolate_equitherm(5.0, curve), 32.0)
    check("midpoint -5 C", interpolate_equitherm(-5.0, curve), 36.0)
    check("clamp +25 C", interpolate_equitherm(25.0, curve), 26.0)
    check("clamp -25 C", interpolate_equitherm(-25.0, curve), 42.0)
    check("none air temp", interpolate_equitherm(None, curve), None)

    print("\nthermostat day/night schedule active target:")
    # 2026-08-26 is Wednesday; expected_hours has True for 7..19, False otherwise.
    day_dt = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
    night_dt = datetime(2026, 8, 26, 22, 0, tzinfo=timezone.utc)
    check("schedule off -> always day", ts.active_target_temperature(night_dt), 22.5)
    sched_json = json.loads(json.dumps(thermostat_json))
    sched_json["Settings"]["DayNightEnabled"] = True
    ts_sched = ThermostatSettings.from_json(sched_json)
    check("schedule on, 12:00 is day", ts_sched.is_day_period(day_dt), True)
    check("schedule on, 22:00 is night", ts_sched.is_day_period(night_dt), False)
    check("schedule on, day target", ts_sched.active_target_temperature(day_dt), 22.5)
    check("schedule on, night target", ts_sched.active_target_temperature(night_dt), 23)

    print("\nbinary protocol vectors (decode + CRC + byte-for-byte round-trip):")
    vec_fri_rsp = bytes.fromhex(
        "3D85A07E8080CC80803D7E8580808080A080BA488980A0A07FA042D8CBA2A080"
        "7F7F880A7F7F7F7F7F7F7F307F7F7F7FF2A0807F857F7E8022A0107FA07E85A0"
        "80A07E8580809A80A08085A0482880807CA922A8AA6494C57D2DCAF225A0D835"
        "7F7F98D97F7F7F7F7F7F7F707F7F7F7F48805D7FA07E80BAD8A0807F7E857F980DAF"
    )
    vec_sat_req = bytes.fromhex(
        "a21a3fe11f1f531f1fa2e11a1f1f1f1f3f1f25d7161f3f3fe03fdd47543d3f1f"
        "e0e017cde0e0e0e0e0e0e0bde0e0e0e06d3f1fe01ae0e11fbd3f8fe03fe11a3f"
        "1f3fe11a1f1f051f3f1f1a3fd7571f1ff136bd3735b60b88f2a2556dba3f477a"
        "e0e01f74e0e0e0e0e0e0e01fe0e0e0e0d71fc2e03fe11f25473f1fe0e11ae007abd7"
    )
    vec_sat_rsp = bytes.fromhex(
        "0391B46A9494D8949C036A9194949494B494AE5C9D94B4B46BB456CCDFB6B494"
        "6B6B9C466B6B6B6B6B6B6B3C6B6B6B6BE6B4946B916B6A9436B4046BB46A91B4"
        "94B46A9194948E94B49491B45CDC94947ABD36BCBE3D80037929DEE631B4CCF1"
        "6B6BACFF6B6B6B6B6B6B6B546B6B6B6B5C94496BB46A94AECCB4946B6A916B8CB650"
    )

    p1, k1 = decode_frame(vec_fri_rsp)
    t1 = decode_telemetry(p1)
    check("fri_rsp k", k1, 0x80)
    check("fri_rsp magic", t1.magic, 0xAA)
    check("fri_rsp plain[127]", p1[127], 0xA6)
    check("fri_rsp dow", t1.day_of_week, 6)
    check("fri_rsp hh:mm", (t1.hour, t1.minute), (21, 53))
    check("fri_rsp uptime_min", t1.uptime_minutes, 42522)
    check("fri_rsp round-trip", encode_frame(p1, k1), vec_fri_rsp)
    check("fri_rsp auto-key round-trip", encode_frame(p1), vec_fri_rsp)
    check("fri_rsp key salt", protocol.derive_key_salt(vec_fri_rsp, k1), 0xB2)

    p2, k2 = decode_frame(vec_sat_req)
    t2 = decode_telemetry(p2)
    check("sat_req k", k2, 0x1F)
    check("sat_req uptime_min", t2.uptime_minutes, 43836)
    check("sat_req air_temp", t2.air_temperature, -3.6)
    check("sat_req boiler_temp", t2.boiler_temperature, 49.9)
    check("sat_req acc_temp", t2.accumulation_temperature, 37.9)
    check("sat_req room_temp", t2.room_temperature, 21.5)
    check("sat_req day_temp", t2.day_temperature, 21.5)
    check("sat_req flag48", t2.handshake_flag, 0)
    check("sat_req comp37", t2.compressor_freq, 34)
    check("sat_req round-trip", encode_frame(p2, k2), vec_sat_req)
    check("sat_req auto-key round-trip", encode_frame(p2), vec_sat_req)
    check("sat_req key salt", protocol.derive_key_salt(vec_sat_req, k2), 0xB2)

    p3, k3 = decode_frame(vec_sat_rsp)
    t3 = decode_telemetry(p3)
    check("sat_rsp k", k3, 0x94)
    check("sat_rsp dow", t3.day_of_week, 7)
    check("sat_rsp hh:mm", (t3.hour, t3.minute), (19, 48))
    check("sat_rsp flag48", t3.handshake_flag, 2)
    check("sat_rsp day_temp", t3.day_temperature, 22.0)
    check("sat_rsp night_temp", t3.night_temperature, 22.0)
    check("sat_rsp round-trip", encode_frame(p3, k3), vec_sat_rsp)
    check("sat_rsp auto-key round-trip", encode_frame(p3), vec_sat_rsp)
    check("sat_rsp key salt", protocol.derive_key_salt(vec_sat_rsp, k3), 0xB2)

    print("\nbuild_response_plain (thermostat, ACK, basic settings, vacation):")
    # Reproduce exact plaintext of Sat 19:48 RSP from Sat 19:48 REQ!
    sat_dt = datetime(2026, 12, 5, 19, 48)
    built_sat = build_response_plain(
        p2,
        sat_dt,
        LocalCommand(day_temperature=22.0, night_temperature=22.0, day_night_enabled=False),
    )
    check("reproduces sat_rsp plaintext byte-for-byte", built_sat, p3)
    check("preserves uptime bytes", built_sat[126:128], p2[126:128])

    # ACK test (req[48]==1 -> rsp[48]==0)
    ack_req = bytearray(p2)
    ack_req[48] = 1
    ack_rsp = build_response_plain(bytes(ack_req), sat_dt, None)
    check("ACK resets flag48 to 0", ack_rsp[48], 0)

    # Basic settings + curve + boost test
    basic_rsp = build_response_plain(
        p2,
        sat_dt,
        LocalCommand(
            heating_on=True,
            heating_mode=1,
            heating_boost=True,
            heating_temp_const=41,
            boiler_on=False,
            equitherm_p20=20,
            equitherm_p10=28,
            equitherm_p0=36,
            equitherm_m10=44,
            equitherm_m20=49,
        ),
    )
    check("basic flag48==2", basic_rsp[48], 2)
    check("basic b23 clears bit7 & sets boost 0x30", basic_rsp[23], 0x33)
    check("basic const water 41", basic_rsp[25], 41)
    check("basic zeros 26..30", basic_rsp[26:31], b"\x00\x00\x00\x00\x00")
    check("basic boiler off -> 0x02", basic_rsp[31], 0x02)
    check("basic pool default 37", basic_rsp[35], 37)
    check("basic curve 79..83", list(basic_rsp[79:84]), [20, 28, 36, 44, 49])

    # Combined Vacation command (thermostat + boiler off in one frame)
    vac_rsp = build_response_plain(
        p2,
        sat_dt,
        LocalCommand(
            day_temperature=16.0,
            night_temperature=16.0,
            day_night_enabled=False,
            boiler_on=False,
        ),
    )
    vac_tel = decode_telemetry(vac_rsp)
    check("vacation flag48==2", vac_tel.handshake_flag, 2)
    check("vacation day==16.0", vac_tel.day_temperature, 16.0)
    check("vacation night==16.0", vac_tel.night_temperature, 16.0)
    check("vacation boiler_on==False", vac_tel.boiler_on, False)

    print("\ndiagnostic mutations of a real cloud write frame:")
    check("mutate same key is bit-identical",
          protocol.mutate_frame(vec_sat_rsp, "reencode_same_key"), vec_sat_rsp)
    m_key = protocol.mutate_frame(vec_sat_rsp, "new_key")
    mp, mk = decode_frame(m_key)
    check("mutate new_key keeps plaintext", mp, p3)
    check("mutate new_key changes key", mk != k3, True)
    mp, mk = decode_frame(protocol.mutate_frame(vec_sat_rsp, "tweak_value"))
    check("mutate tweak_value day +0.5", decode_telemetry(mp).day_temperature, 22.5)
    check("mutate tweak_value keeps key", mk, k3)
    mp, _ = decode_frame(protocol.mutate_frame(vec_sat_rsp, "tweak_time"))
    check("mutate tweak_time minute +1", mp[125], 49)
    edge = bytearray(p3)
    edge[125] = 59
    edge[50:52] = b"\xff\xff"
    edge_raw = protocol.encode_frame(bytes(edge), k3)
    mp, _ = decode_frame(protocol.mutate_frame(edge_raw, "tweak_time"))
    check("mutate tweak_time at :59 steps back, hour kept", (mp[124], mp[125]), (edge[124], 58))
    mp, _ = decode_frame(protocol.mutate_frame(edge_raw, "tweak_value"))
    check("mutate tweak_value does not overflow", mp[50:52], b"\xfa\xff")

    # Bridge methods to HA models
    snap_loc = t2.to_snapshot("0000aabbccddeeff", last_data=sat_dt)
    ts_loc = t2.to_thermostat("0000aabbccddeeff", pending=False)
    bs_loc = t2.to_basic_settings("0000aabbccddeeff", mac="AABBCCDDEEFF", pending=False)
    check("bridge snap air", snap_loc.air_temperature, -3.6)
    check("bridge ts day", ts_loc.day_temperature, 21.5)
    check("bridge bs equit_curve", bs_loc.equit_curve, 6)
    check("bridge bs curve P0", bs_loc.equitherm_curve["P0"], 38)

    bs_cloud = BasicSettings.from_body(
        "0000aabbccddeeff",
        "CLOUDMAC1234",
        {
            "HeatSet": {
                "Heat": False,
                "HeatingMode": 1,
                "EquitCurve": 3,
                "Boost": False,
                "EmergencyMode": True,
                "ExtendedHeatSet": {"Regulation": 2, "LeadingThermostat": 0},
            },
            "HeatTemp_Const": 35,
            "HeatTempEqCustom_P20": 26,
            "HeatTempEqCustom_P10": 31,
            "HeatTempEqCustom_P0": 34,
            "HeatTempEqCustom_M10": 37,
            "HeatTempEqCustom_M20": 39,
            "BoilerSet": {"Boiler": True, "Boost": False, "Sensor": True},
            "BoilerTemp": 45,
            "PoolSet": {"Pool": True, "Boost": False},
            "PoolTemp": 30,
            "AccSecure": False,
        },
    )
    bs_merged = t2.to_basic_settings(
        "0000aabbccddeeff",
        mac="AABBCCDDEEFF",
        pending=False,
        existing_basic=bs_cloud,
    )
    check("merge preserves equit_curve", bs_merged.equit_curve, 3)
    check("merge preserves emergency_mode", bs_merged.emergency_mode, True)
    check("merge preserves pool_on", bs_merged.pool_on, True)
    check("merge preserves acc_secure", bs_merged.acc_secure, False)
    check("merge preserves cloud mac", bs_merged.mac, "CLOUDMAC1234")
    check("merge updates boiler_temp from telemetry", bs_merged.boiler_temp, t2.boiler_temp)
    check("merge updates heating_on from telemetry", bs_merged.heating_on, t2.heating_on)

    print()
    if failures:
        sys.exit(f"{failures} check(s) FAILED")
    print("all checks passed")


if __name__ == "__main__":
    main()
