# Binární protokol TnG-Air (130 B lokální komunikace)

Dokument shrnuje výsledky reverzní analýzy přímé komunikace tepelného čerpadla **TnG-Air HE1100Si** se serverem `tngsmart.cz` (`81.2.194.227:80`) a zachycené dekódované rámce pro další vývojáře.

## 1. Úvod a aktuální stav

- **Plně rozluštěno (`100 %` ověřeno proti reálným rámcům):**
  - dekódování i kódování všech 130B binárních rámců včetně přesného odvození XOR klíče `k` z CRC (`k = perm_b((crc & 0xFF) ^ (crc >> 8) ^ 0xB2)` — ověřeno na 16/16 autentických rámcích),
  - výpočet a ověření kontrolního součtu CRC-16-MODBUS (`init = 0xC4FD`),
  - lokální čtení minutové telemetrie včetně detailních provozních hodnot (`op_temp_1..4`, frekvence kompresoru, uptime čerpadla),
  - transparentní HTTP/1.1 proxy přeposlání na `81.2.194.227:80` a návrat odpovědi čerpadlu (využívá režim `local_read_cloud_write`).
- **Stav lokálního zápisu (`v0.8.0` — plně funkční a ověřeno v praxi):**
  - Příčina selhávání lokálních zápisů v `v0.6.x` byla odhalena pomocí diagnostického režimu (`v0.7.1`, mutace `new_key`): klíč `k` není náhodný, čerpadlo si ho před dešifrováním samo odvozuje z CRC na konci rámce.
  - Po opravě výpočtu `k` v `encode_frame()` (`k = perm_b((crc & 0xFF) ^ (crc >> 8) ^ key_salt)`) prošly živé testy v režimu `hybrid` napoprvé (`attempt 1/3 → flag48=1 → ACK 0`) pro termostat (`day_temperature`) i základní nastavení (`boiler_temp`, `heating_on=False/True`).

---

## 2. HTTP transport (port 80, bez TLS)

### Periodická telemetrie a řízení (`každých 60 s`)

**Požadavek (`Čerpadlo → Server`):**

```http
POST /api/Communication/<device_id> HTTP/1.0
Host: tngsmart.cz
Content-Type: application/binary
Content-Length: 130
Connection: close

<130 binárních bajtů>
```

> `<device_id>` má délku 16 hexadecimálních znaků (např. `0000aabbccddeeff`), přičemž posledních 12 znaků odpovídá MAC adrese komunikačního modulu (`aabbccddeeff`).

**Odpověď (`Server → Čerpadlo`, přesně 676 B odpovídající IIS 10.0 / ASP.NET):**

```http
HTTP/1.1 200 OK
Cache-Control: no-cache
Pragma: no-cache
Content-Type: application/json; charset=utf-8
Expires: -1
Server: Microsoft-IIS/10.0
X-Powered-By: ASP.NET
Referrer-Policy: no-referrer
Strict-Transport-Security: max-age=15768000
X-Frame-Options: deny
X-XSS-Protection: 1; mode=block
X-Content-Type-Options: nosniff
Date: Sat, 05 Dec 2026 23:18:07 GMT
Connection: close
Content-Length: 262

"<260 VELKÝCH HEX ZNAKŮ = 130 BAJTŮ>"
```

### Kontrola firmwaru (občasný GET)

```http
GET /api/software_eth/<device_id>/255 HTTP/1.0
GET /api/software/<device_id>/255 HTTP/1.0
Host: tngsmart.cz
Connection: close
```

- V online/proxy režimu lze přeposlat na `http://81.2.194.227:80` s hlavičkou `Host: tngsmart.cz` a odpověď uložit do cache.
- V offline režimu je nutné vrátit `204 No Content` (nebo nacachovanou předchozí odpověď z cloudu), aby se nespustil nežádoucí firmware update.

---

## 3. Kódování, permutace a CRC-16-MODBUS

Každý 130B rámec na drátě (`wire[0..129]`) se skládá ze dvou částí:

1. **`wire[0..127]`** — zakódovaný 128B plaintext `plain[0..127]` pomocí:
   - XORu s jednobajtovou maskou odvozenou z CRC: `mask = (crc & 0xFF) ^ (crc >> 8) ^ 0xB2`,
   - vnitrobajtové permutace bitů `BM`,
   - permutace indexů bajtů `P2W[0..127]`.
   *(Protože `perm_b` je lineární vůči XORu, platí ekvivalentně `wire[P2W[i]] = perm_b(plain[i]) ^ k`, kde **`k = perm_b((crc & 0xFF) ^ (crc >> 8) ^ 0xB2)`**.)*
2. **`wire[128..129]`** — nezašifrovaný 16bitový kontrolní součet **CRC-16-MODBUS** (little-endian, polynom `0xA001`, počáteční hodnota **`init = 0xC4FD`**) spočítaný nad čistým polem `plain[0..127]`.

### Konstanty a odvození klíče `k`

```python
BM = {0: 5, 1: 3, 2: 4, 3: 1, 4: 7, 5: 6, 6: 2, 7: 0}
PERM = (6, 3, 0, 1, 2, 4, 5)
MASK = 0x1C
KEY_XOR_SALT = 0xB2

P2W = [
    sum(((p >> ib) & 1) << ob for ib, ob in enumerate(PERM)) ^ MASK
    for p in range(128)
]
```

- **Klíč `k` není náhodný!** Čerpadlo při příjmu nejprve přečte `c0 = wire[128]` a `c1 = wire[129]`, vypočte `mask = c0 ^ c1 ^ 0xB2` (tj. `k = perm_b(mask)`), dešifruje celých 128 B a teprve poté ověří CRC. Jakýkoliv jiný klíč `k` způsobí selhání CRC na straně čerpadla.
- Při dekódování příchozího rámce lze navíc konstantu `salt = unperm_b(k) ^ wire[128] ^ wire[129]` (na HE1100Si vždy `0xB2`) dynamicky odvodit z požadavku čerpadla (`derive_key_salt()`).
- Referenční implementace dekodéru a enkodéru v čistém Pythonu (stdlib) je v [`custom_components/tngair/api/protocol.py`](../custom_components/tngair/api/protocol.py) a ověřené testy jsou v [`tools/test_offline.py`](../tools/test_offline.py).

---

## 4. Mapa všech 128 bajtů `plain[0..127]`

### Ověřená pole a příznaky

| Index (`plain`) | Typ | Význam | Poznámky / bity |
|---|---|---|---|
| `0` | `uint8` | Magic header | Vždy `0xAA` |
| `3` | `uint8` | Stavový bajt čerpadla | Bit 1 (`0x02`) = požadavek bojleru (`boiler_demand`). *Pozn.: u HE1100Si zůstává bit 1 často nastavený na `1` i během ohřevu akumulace, proto samotný nestačí pro rozlišení polohy 3cestného ventilu.* |
| `7..8` | `int16` LE | Provozní teplota 1 (`°C × 10`) | Teplota výstupní topné vody / kondenzátoru (`op_temp_1`) |
| `9..10` | `int16` LE | Provozní teplota 2 (`°C × 10`) | Teplota zpátečky (`op_temp_2`) |
| `11..12` | `int16` LE | Provozní teplota 3 (`°C × 10`) | Teplota výparníku / chladiva (`op_temp_3`) |
| `13..14` | `int16` LE | Provozní teplota 4 (`°C × 10`) | Teplota na výstupu kompresoru (`op_temp_4`) |
| `15..16` | `int16` LE | **Venkovní teplota** (`°C × 10`) | Se znaménkem, např. `-36` = `-3.6 °C` |
| `17..18` | `int16` LE | **Teplota bojleru TUV** (`°C × 10`) | Např. `499` = `49.9 °C` |
| `19..20` | `int16` LE | **Teplota akumulace** (`°C × 10`) | Např. `379` = `37.9 °C` |
| `21..22` | `int16` LE | **Pokojová teplota** (`°C × 10`) | Např. `215` = `21.5 °C` |
| **`23`** | `uint8` | **Bitmaska topení (`HeatSet`)** | Bit 0 (`0x01`): Topení ZAP/VYP<br>Bit 1 (`0x02`): Režim (`1` = ekviterm, `0` = konstantní teplota)<br>Bit 4 (`0x10`): Boost topení (aktivní v REQ; při zápisu nastavit bity `0x30`, při vypnutí `0x30` nulovat)<br>Bit 7 (`0x80`): stavový bit z čerpadla — **při zápisu nulovat (`val & 0x7F`)** |
| **`25`** | `uint8` | **Konstantní teplota topné vody** (`°C`) | Celá čísla °C (např. `41`, `42`) |
| `26..30` | `5× uint8` | Aktivní ekvitermní křivka (čtení) | `[+20°, +10°, 0°, -10°, -20°]`, např. `[15, 25, 38, 45, 50]`. Při zápisu základního nastavení posílá server `[0, 0, 0, 0, 0]`. |
| **`31`** | `uint8` | **Bitmaska bojleru (`BoilerSet`)** | Bit 0 (`0x01`): Bojler ZAP/VYP (při vypnutí poslat `0x02`, při zapnutí `0x01`/`0x03`)<br>Bit 1 (`0x02`): Senzor bojleru<br>Bit 2 (`0x04`): Boost TUV (při zapnutí poslat `0x07` = `0x01 \| 0x02 \| 0x04`) |
| **`33`** | `uint8` | **Cílová teplota bojleru** (`°C`) | Celá čísla °C (např. `50`, `51`) |
| `35` | `uint8` | Cílová teplota bazénu (`°C`) | Při zápisu poslat stávající hodnotu (výchozí `37`) |
| `37` | `uint8` | **Výkon / frekvence kompresoru** | `0` když kompresor stojí, při chodu např. `18..34` |
| **`48`** | `uint8` | **Handshake zápisu nastavení** | `0` = klid<br>`2` = server posílá novou konfiguraci čerpadlu<br>`1` = čerpadlo změnu přijalo a potvrzuje ji (server následně odpoví `0`) |
| **`49`** | `uint8` | **Režim termostatu (Rozvrh)** | `1` = ruční režim (`Standard`), `2` = týdenní rozvrh den/noc |
| **`50..51`** | `uint16` LE | **Denní cílová teplota pokoje** (`°C × 10`) | Např. `215` = `21.5 °C`, `220` = `22.0 °C`, Dovolená `160` = `16.0 °C` |
| **`52..53`** | `uint16` LE | **Noční cílová teplota pokoje** (`°C × 10`) | Stejný formát jako `50..51` |
| **`79..83`** | `5× uint8` | **Zapisovatelné body ekvitermní křivky** | `[+20°, +10°, 0°, -10°, -20°]` — po přijetí čerpadlem se promítnou i do `26..30` |
| `123` | `uint8` | **Den v týdnu (ze serveru)** | .NET `DayOfWeek + 1`: `Ne=1, Po=2, Út=3, St=4, Čt=5, Pá=6, So=7`; v Pythonu `((dt.weekday() + 1) % 7) + 1` |
| `124` | `uint8` | **Místní hodina (ze serveru)** | `0..23` (čerpadlo v REQ posílá `25` jako neplatný/výchozí čas před synchronizací) |
| `125` | `uint8` | **Místní minuta (ze serveru)** | `0..59` (čerpadlo v REQ posílá `0`) |
| `126..127` | `uint16` LE | **Uptime čítač čerpadla (minuty)** | Zvyšuje se o `+1` každou minutu — v odpovědi je nutné zachovat hodnotu z REQ |

### Pozorované / částečně určené bajty

| Index (`plain`) | Pozorované hodnoty (hex) | Stav / poznámka |
|---|---|---|
| `1..2` | `d1 82` | Konstantní napříč všemi zachycenými snímky |
| `4..6` | `09 01 00` | Konstantní napříč snímky |
| `24` | `38` | Pevné / interní nastavení topného okruhu |
| `42..43` | `62 0e` | Konstantní napříč snímky |
| `54..74` | `c0 01 7f c0 01 7f c0 01 7f c0 01 7f c0 01 7f c0 ff 7f c0 ff 7f` | 7 × 3 bajty — pravděpodobně 24h bitmaska týdenního rozvrhu Po–Ne (`5×` pracovní dny `c0 01 7f`, `2×` víkend `c0 ff 7f`) |
| `75..78` | `00 01 06 00` | Bajt `76` odpovídá `EquitCurve = 6` (`Vlastní` křivka) |
| `84..90` | `01 01 01 00 14 00 00 f6` | Pravděpodobně `ExtendedHeatSet` / pomocné limity a konstanty |
| `91..121` | `ff` × 31 | Nevyužitá / výplňová oblast |
| `122` | `02` | Konstantní napříč snímky |

---

## 5. Pravidla handshake zápisu (`flag48`)

1. **Klidový stav:** Čerpadlo posílá `plain[48] == 0`. Server v odpovědi zkopíruje rámec z REQ, doplní aktuální místní čas (`123..125`), zachová `126..127` a ponechá `rsp[48] = 0`.
2. **Odeslání změny ze serveru (`0 → 2`):** Pokud v klidovém stavu (`req[48] == 0`) čeká příkaz, server nastaví `rsp[48] = 2` a upraví jen dotčená pole:
   - **Termostat:** `rsp[49]` (`1` = ruční, `2` = rozvrh), `rsp[50..51]` (denní teplota `× 10`), `rsp[52..53]` (noční teplota `× 10`). Bajty `23..35` se nemění.
   - **Základní nastavení čerpadla:** `rsp[23]` (vynulovat bit `0x80`, Boost bity `0x30`), `rsp[25]`, `rsp[26:31] = b"\x00\x00\x00\x00\x00"`, `rsp[31]`, `rsp[33]`, `rsp[35] = pool_temp`, `rsp[79..83]`.
3. **Potvrzení čerpadlem (`1 → 0`):** V následujícím cyklu (obvykle za 60 s) čerpadlo odešle požadavek s `req[48] == 1` a již aktualizovanými hodnotami. Server potvrdí převzetí vrácením `rsp[48] = 0`.

---

## 6. Zachycené a dekódované reálné rámce (anonymizované)

Všechny níže uvedené hex řetězce prošly ověřením přes `decode_frame()` a mají platný CRC-16-MODBUS.

### Sada A — Funkční zápis z cloudu přeposlaný přes lokální proxy

Zápis cílové denní teploty z `21.5 °C` na `22.0 °C` při průchodu přes lokální HTTP/1.1 proxy na `81.2.194.227`:

#### A1 — Odpověď cloudu se zápisovým příkazem (`00:18:07`)

- **Parametry:** `k = 0x93`, `flag48 = 2`, `mode49 = 1`, `day = 22.0 °C`, `night = 21.5 °C`, `dow = 1 (Ne)`, čas `00:18`, `uptime = 44106`, `comp = 19`, `air = -5.9 °C`, `room = 21.4 °C`
- **Wire (130 B):**
  `0496B36D9393DF939B2E6D9693939393B393A95B9A93B3B36CB351CBD8B1B3936C6C9B9D6C6C6C6C6C6C6C936C6C6C6CE1B3936C966C6D9331B3036CB36D96B393B36D9693938993B39396B35B3B939320BA31BBB9D2CBA6E40EF1E136B38F7E6C6CB3C06C6C6C6C6C6C6C1B6C6C6C6C5B934E6CB36D93A9CBB3936C6D966C8BC9E7`
- **Plain (128 B):**
  `aad1820b090100a00146012600f301c5ffed019d01d6008338290f19262d320300320000001300000000620e000000000201dc00d700c0017fc0017fc0017fc0017fc0017fc0ff7fc0ff7f000106000f19262d3201010100140000f6ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff020100124aac`

#### A2 — Potvrzení čerpadla a ACK odpověď o minutu později (`00:19:07`)

Čerpadlo potvrdilo změnu (`req[48] == 1`) a přijalo `day = 22.0 °C`; server v odpovědi shodil `flag48` na `0`:

- **Parametry:** `k = 0x44`, `flag48 = 0`, `mode49 = 1`, `day = 22.0 °C`, `night = 21.5 °C`, `dow = 1 (Ne)`, čas `00:19`, `uptime = 44107`, `comp = 18`
- **Wire (130 B):**
  `D34164BA4444084444F9BA414444444464447E8C4D446464BB64861C0F666444BBBB4C6ABBBBBBBBBBBBBB44BBBBBBBB366444BB41BBBA44E664D4BB64BA41644464BA4144445E44644441648CCC4444F76DE66C6EFF347133D92636E164701BBBBB6417BBBBBBBBBBBBBBECBBBBBBBB8C4499BB64BA447E1C6444BBBA41BB5CA9F0`
- **Plain (128 B):**
  `aad1820b0901009f0145012500ee01c5ffed019d01d6008338290f19262d320300320000001200000000620e000000000001dc00d700c0017fc0017fc0017fc0017fc0017fc0ff7fc0ff7f000106000f19262d3201010100140000f6ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff020100134bac`

---

### Sada B — Lokálně vygenerované zápisy ignorované čerpadlem

Snaha snížit denní teplotu na `21.0 °C` čistě lokálně; čerpadlo na oba rámce odpovědělo v dalším cyklu opět `flag48 = 0` se starou teplotou `21.5 °C`:

#### B1 — Lokální pokus 1 (`18:03:27`)

- **Parametry:** `k = 0xBD`, `flag48 = 2`, `mode49 = 1`, `day = 21.0 °C`, `night = 21.5 °C`, `dow = 1 (Ne)`, čas `18:03`, `uptime = 45171`, `comp = 34`, `air = -3.0 °C`, `room = 21.3 °C`
- **Wire (130 B):**
  `30B89D43BDBDF1BDB50043B8BDBDBDBD9DBD8775B4BD9D9D429D7FE5F69F9DBD4242B551424242424242423542424242CF9DBD42B84243BD1F9D2D429D43B89DBD9D43B8BDBDA7BD9DBDB89D75F5BDBDA9941F9597D1A9F06008DFCF189D8FB042429D7C42424242424242954242424275BD60429D43BD87E59DBD4243B842A59EAE`
- **Plain (128 B):**
  `aad1820b09010063010d014400c201e2fff6014401d5008338290f19262d320300320000002200000000620e000000000201d200d700c0017fc0017fc0017fc0017fc0017fc0ff7fc0ff7f000106000f19262d3201010100140000f6ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff0201120373b0`

#### B2 — Lokální pokus 2 o minutu později (`18:04:27`)

- **Parametry:** `k = 0x08`, `flag48 = 2`, `mode49 = 1`, `day = 21.0 °C`, `night = 21.5 °C`, `dow = 1 (Ne)`, čas `18:04`, `uptime = 45172`, `comp = 34`
- **Wire (130 B):**
  `850D28F60808440800B5F60D08080808280832C001082828F728CA50432A2808F7F700DCF7F7F7F7F7F7F780F7F7F7F77A2808F70DF7F608AA2898F728F60D280828F60D0808120828080D28C04008080E21AA2022541C6DF5BD6A7AAD28881DF7F728C9F7F7F7F7F7F7F718F7F7F7F7C008D5F728F60832502808F7F60DF710E974`
- **Plain (128 B):**
  `aad1820b090100660110014400c401e1fff7014801d5008338290f19262d320300320000002200000000620e000000000201d200d700c0017fc0017fc0017fc0017fc0017fc0ff7fc0ff7f000106000f19262d3201010100140000f6ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff0201120474b0`

### Bajt-po-bajtu porovnání funkčního cloudového zápisu (A1) vs. ignorovaného lokálního zápisu (B1)

Ze všech `128` bajtů plaintextu je **114 bajtů 100 % identických**. Jediných `14` rozdílných offsetů je výhradně aktuální telemetrie čerpadla, nový setpoint a čas/uptime:

| Offset (`plain`) | A1 (cloud, přijato) | B1 (lokální, ignorováno) | Význam |
|---|---|---|---|
| `7` | `0xA0` | `0x63` | `op_temp_1` LSB (živý senzor) |
| `9` | `0x46` | `0x0D` | `op_temp_2` LSB (živý senzor) |
| `11` | `0x26` | `0x44` | `op_temp_3` LSB (živý senzor) |
| `13` | `0xF3` | `0xC2` | `op_temp_4` LSB (živý senzor) |
| `15` | `0xC5` | `0xE2` | Venkovní teplota LSB (živý senzor) |
| `17` | `0xED` | `0xF6` | Teplota bojleru LSB (živý senzor) |
| `19` | `0x9D` | `0x44` | Teplota akumulace LSB (živý senzor) |
| `21` | `0xD6` | `0xD5` | Pokojová teplota LSB (živý senzor) |
| `37` | `0x13` (`19`) | `0x22` (`34`) | Frekvence kompresoru |
| `50` | `0xDC` (`22.0 °C`) | `0xD2` (`21.0 °C`) | Cílová denní teplota LSB |
| `124` | `0x00` (`00 h`) | `0x12` (`18 h`) | Místní hodina |
| `125` | `0x12` (`18 min`) | `0x03` (`03 min`) | Místní minuta |
| `126` | `0x4A` | `0x73` | Uptime LSB |
| `127` | `0xAC` | `0xB0` | Uptime MSB |

---

### Sada C — Referenční testovací vektory (`tools/test_offline.py`)

#### C1 — `fri_rsp` (`21:53`, pátek, klidový stav)

- **Parametry:** `k = 0x80`, `flag48 = 0`, `mode49 = 1`, `day = 21.5 °C`, `night = 21.5 °C`, `dow = 6 (Pá)`, čas `21:53`, `uptime = 42522`, `comp = 19`, `op = (36.9, 29.4, 6.8, 46.9)`, `air = -3.2 °C`, `boiler = 50.3 °C`, `acc = 37.5 °C`, `room = 21.1 °C`
- **Wire (130 B):**
  `3D85A07E8080CC80803D7E8580808080A080BA488980A0A07FA042D8CBA2A0807F7F880A7F7F7F7F7F7F7F307F7F7F7FF2A0807F857F7E8022A0107FA07E85A080A07E8580809A80A08085A0482880807CA922A8AA6494C57D2DCAF225A0D8357F7F98D97F7F7F7F7F7F7F707F7F7F7F48805D7FA07E80BAD8A0807F7E857F980DAF`
- **Plain (128 B):**
  `aad1820b090100710126014400d501e0fff7017701d30083382a0f19262d320300320000001300000000620e000000000001d700d700c0017fc0017fc0017fc0017fc0017fc0ff7fc0ff7f000106000f19262d3201010100140000f6ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff020615351aa6`

#### C2 — `sat_req` (požadavek z čerpadla před změnou, sobota)

- **Parametry:** `k = 0x1F`, `flag48 = 0`, `mode49 = 1`, `day = 21.5 °C`, `night = 21.5 °C`, `dow = 0`, čas `25:00`, `uptime = 43836`, `comp = 34`, `op = (40.3, 29.4, 6.8, 48.1)`, `air = -3.6 °C`, `boiler = 49.9 °C`, `acc = 37.9 °C`, `room = 21.5 °C`
- **Wire (130 B):**
  `a21a3fe11f1f531f1fa2e11a1f1f1f1f3f1f25d7161f3f3fe03fdd47543d3f1fe0e017cde0e0e0e0e0e0e0bde0e0e0e06d3f1fe01ae0e11fbd3f8fe03fe11a3f1f3fe11a1f1f051f3f1f1a3fd7571f1ff136bd3735b60b88f2a2556dba3f477ae0e01f74e0e0e0e0e0e0e01fe0e0e0e0d71fc2e03fe11f25473f1fe0e11ae007abd7`
- **Plain (128 B):**
  `aad1820b090100930126014400e101dcfff3017b01d70083382a0f19262d320300320000002200000000620e000000000001d700d700c0017fc0017fc0017fc0017fc0017fc0ff7fc0ff7f000106000f19262d3201010100140000f6ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff020019003cab`

#### C3 — `sat_rsp` (`19:48`, sobota, zápis `day = 22.0`, `night = 22.0`)

- **Parametry:** `k = 0x94`, `flag48 = 2`, `mode49 = 1`, `day = 22.0 °C`, `night = 22.0 °C`, `dow = 7 (So)`, čas `19:48`, `uptime = 43836`, `comp = 34`
- **Wire (130 B):**
  `0391B46A9494D8949C036A9194949494B494AE5C9D94B4B46BB456CCDFB6B4946B6B9C466B6B6B6B6B6B6B3C6B6B6B6BE6B4946B916B6A9436B4046BB46A91B494B46A9194948E94B49491B45CDC94947ABD36BCBE3D80037929DEE631B4CCF16B6BACFF6B6B6B6B6B6B6B546B6B6B6B5C94496BB46A94AECCB4946B6A916B8CB650`
- **Plain (128 B):**
  `aad1820b090100930126014400e101dcfff3017b01d70083382a0f19262d320300320000002200000000620e000000000201dc00dc00c0017fc0017fc0017fc0017fc0017fc0ff7fc0ff7f000106000f19262d3201010100140000f6ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff020713303cab`

---

## 7. Co už bylo vyzkoušeno při ladění lokálního zápisu (`v0.6.1`–`v0.6.6`) a otevřené hypotézy

### Vyzkoušeno a vyloučeno

1. **Verze HTTP protokolu:** Přechod z `HTTP/1.0` (`aiohttp.web`) na čisté `HTTP/1.1` přes `asyncio.start_server`.
2. **Přesné IIS/10.0 hlavičky a velikost odpovědi:** Sestavení přesné 676B odpovědi (414 B hlaviček včetně `Date`, `Connection: close`, `Content-Length: 262` + 262 B `"<260 HEX>"`).
3. **TCP segmentace a ukončení:** `TCP_NODELAY`, zápis hlaviček i těla v jediném segmentu (`P.`) a oddělené odeslání `FIN` (`F.`) — identický TCP sled jako při úspěšném přeposlání `00:18:07`.
4. **Časování odpovědi:** Vyzkoušena zpoždění `0 ms`, `35 ms`, `50 ms` i `120 ms`.
5. **Pole termostatu:** Vyzkoušen zápis pouze `day_temperature` (shodně s webovým UI) i obou polí (`day` + `night`) současně.
6. **XOR klíč `k`:** Testován náhodný klíč `0..255` i fixní klíč `0x93` zachycený z funkční cloudové odpovědi.
7. **Cloud-assisted odpověď (`v0.6.6`):** V hybridním režimu server nejprve přeposlal požadavek čerpadla na `81.2.194.227:80`, převzal z odpovědi cloudu přesné načasování i použitý XOR klíč `k`, zakódoval lokální změnu (`flag48 = 2`, `day = 22.0`) a odeslal ji čerpadlu místo klidové odpovědi cloudu. Přesto všech 5 pokusů po sobě vypršelo bez potvrzení (`flag48 = 1`).

### Rozuzlení (`v0.7.1` diagnostický režim → ověřeno v `v0.7.2` / `v0.8.0`)

Pomocí diagnostické služby `tngair.set_diagnostics` (přidané v `v0.7.1`) se podařilo přesně izolovat příčinu:

1. **`reencode_same_key`** (bitově shodný 130B rámec ze serveru) — **přijato okamžitě na 1. cyklus**.
2. **`new_key`** (100 % shodný plaintext i CRC z cloudu, změněn pouze 1bajtový klíč `k`: `0x40 → 0x53`, `0xDB → 0x1F`, `0x51 → 0x2A`) — **všechny 3 mutované cykly čerpadlo odmítlo**, a hned 4. nemutovaný cyklus (`k = 0x7A`) **přijalo okamžitě** (`flag48 = 1` v následující minutě).
3. Z `RAW` logů byl následně určen přesný deterministický vztah platný pro **16 ze 16 autentických rámců** (jak `REQ`, tak `RSP`):
   `k = perm_b((crc & 0xFF) ^ (crc >> 8) ^ 0xB2)`.
4. Tím se vysvětlilo i selhání dřívějšího `v0.6.6` *cloud-assisted* pokusu: přebíral klíč `k` z *klidové* odpovědi cloudu (s jiným CRC), nikoliv z CRC vlastního zápisového rámce.
5. Po opravě `encode_frame()` byly na reálném čerpadle HE1100Si v režimu `hybrid` úspěšně a napoprvé potvrzeny (`attempt 1/3 → flag48 = 1 → ACK 0`) lokální zápisy `day_temperature`, `boiler_temp`, `heating_on=False` i `heating_on=True`.
6. Jako vedlejší nález logování `404` ukázalo, že čerpadlo vedle `/api/software_eth/<id>/255` posílá také `GET /api/software/<id>/255` (doplněno do `local_server.py`).
