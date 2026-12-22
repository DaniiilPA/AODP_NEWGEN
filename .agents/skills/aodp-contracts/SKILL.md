---
name: aodp-contracts
description: >-
  Technical reference for Albion Online Data Project (AODP) NATS streams,
  albiondata-client -i HTTP ingest payloads, ao-bin-dumps URLs, and our
  private myorders.ingest auto-sync contract. Use when implementing Stage 0
  probing, Stage 1 catalog sync, Stage 2 market ingestion, or Stage 4/6
  own-order tracking.
---

# AODP & Ingest Contracts Reference

## 1. Public AODP NATS Broker

- **Username:** `public`
- **Password:** `thenewalbiondata`
- **Regional URLs:**
  - Europe: `nats://public:thenewalbiondata@nats.albion-online-data.com:34222`
  - West (Americas): `nats://public:thenewalbiondata@nats.albion-online-data.com:4222`
  - East (Asia): `nats://public:thenewalbiondata@nats.albion-online-data.com:24222`
- **Primary Subjects (use `.deduped` — server-side 5-minute dedup window):**
  - `marketorders.deduped`
  - `markethistories.deduped`
  - `goldprices.deduped`

## 2. `albiondata-client -i` HTTP Ingest

Launch the client pointing to our private endpoint:
```powershell
albiondata-client -i "https://<YOUR_DOMAIN>/<INGEST_SECRET>"
```
(Use `http://127.0.0.1:8000/<INGEST_SECRET>` locally. Do **not** use `http+pow://` — our private endpoint uses a secret URL prefix instead of Proof-of-Work.)

Expected POST paths:
- `POST /<INGEST_SECRET>/marketorders.ingest`
- `POST /<INGEST_SECRET>/markethistories.ingest`
- `POST /<INGEST_SECRET>/goldprices.ingest`

### `MarketOrder` JSON Shape (verified from `ao-data/albiondata-client/lib/market.go`)
HTTP upload wrapper (`MarketUpload`):
```json
{
  "Orders": [
    {
      "Id": 6905364514,
      "ItemTypeId": "T5_RELIC",
      "ItemGroupTypeId": "T5_RELIC",
      "LocationId": "3005",
      "QualityLevel": 1,
      "EnchantmentLevel": 0,
      "UnitPriceSilver": 11300000,
      "Amount": 18,
      "AuctionType": "offer",
      "Expires": "2026-12-31T01:29:20.14347"
    }
  ]
}
```
Important notes:
- **`LocationId` is a string** with leading zeros (e.g., `"0007"` Thetford, `"1002"` Lymhurst, `"2004"` Bridgewatch, `"3003"` Black Market, `"3005"` Caerleon, `"4002"` Fort Sterling, `"5003"` Brecilien — verify full list from `world.txt`). **Store as `VARCHAR(64)`!**
- **`AuctionType`:** `"request"` = Buy order, `"offer"` = Sell order.
- **`QualityLevel`:** `1` Normal, `2` Good, `3` Outstanding, `4` Excellent, `5` Masterpiece.
- **`UnitPriceSilver`:** **Source-dependent!** Direct HTTP `-i` (`my_client`) sends values **scaled by `10000`** (`7387690000` -> `738769` silver), while live AODP NATS (`aodp_nats`) sends **already whole silver** (`111` -> `111` silver). Both were verified live on `2026-12-21` — see Section 5 comparison table before writing normalization logic!

## 3. Private Own-Order Sync (`myorders.ingest`)

Stock `ao-data/albiondata-client` does **not** forward the player's "My Orders" tab. However, `client/operations.go` already defines these Photon opcodes:
- `opAuctionGetMyOpenRequests`
- `opAuctionGetMyOpenOffers`
- `opAuctionGetMyOpenAuctions`
- `opAuctionCreateRequest`
- `opAuctionModifyAuction`
- `opAuctionAbortRequest`

Our backend exposes `POST /<INGEST_SECRET>/myorders.ingest` accepting a snapshot of the player's active orders:
```json
{
  "AuctionType": "request",
  "CharacterName": "MainTrader",
  "LocationId": "3005",
  "IsFullSnapshot": true,
  "Orders": [
    {
      "Id": 123456789,
      "ItemTypeId": "T6_RUNE",
      "LocationId": "3005",
      "QualityLevel": 1,
      "EnchantmentLevel": 0,
      "UnitPriceSilver": 24500000,
      "Amount": 500,
      "AuctionType": "request",
      "Expires": "2027-01-20T12:00:00"
    }
  ]
}
```
This lets `order-watcher` know exact `my_order_id` values automatically once a tiny ~50-line fork of `albiondata-client` is built in Stage 6, while still working via manual/REST CRUD during Stage 4–5.

## 4. Game Data Dumps (`ao-bin-dumps`)

- Items (multilingual RU/EN names & IDs):
  `https://raw.githubusercontent.com/ao-data/ao-bin-dumps/master/formatted/items.json`
- World / Locations:
  `https://raw.githubusercontent.com/ao-data/ao-bin-dumps/master/formatted/world.txt`
- Repo: `https://github.com/ao-data/ao-bin-dumps`

## 5. Verified Live Stage 0 Observations (2026-12-21, Europe NATS)

Captured directly from `nats.albion-online-data.com:34222` using `scripts/probe_aodp.py`:

### `marketorders.deduped` (`tests/fixtures/nats_marketorders_deduped.json`, 3 samples)
- **Top-level shape:** single order JSON object per NATS message (NOT wrapped in `{"Orders": [...]}` like HTTP `-i`).
- **Exact fields:** `Id` (`int`), `ItemTypeId` (`str`), `ItemGroupTypeId` (`str`), `LocationId` (`int`), `QualityLevel` (`int`), `EnchantmentLevel` (`int`), `UnitPriceSilver` (`int`), `Amount` (`int`), `AuctionType` (`"request" | "offer"`), `Expires` (`str`, naive ISO-8601 UTC timestamp such as `"2027-01-20T13:20:46.049312"`).
- **`UnitPriceSilver` scaling:** **Already whole silver** in live AODP NATS (`T4_BUTTER` buy orders observed at `111`, `100`, `68`, matching `markethistories.deduped` `SilverAmount / ItemAmount`: `390850 / 1232 ≈ 317`, `544 / 8 = 68`). Do **NOT** divide NATS `marketorders.deduped` `UnitPriceSilver` by `10000`! (By contrast, direct HTTP `-i` payloads are scaled by `10000` — see the comparison table below.)
- **`LocationId` type:** arrives as **`int`** (e.g., `2004`) on NATS, even though HTTP upload JSON and `albiondata-client` use strings with leading zeros (e.g., `"0007"`). Stage 2 normalization must accept `int | str` and normalize to zero-padded `VARCHAR(64)` strings (e.g., `7` -> `"0007"`).

### `markethistories.deduped` (`tests/fixtures/nats_markethistories_deduped.json`, 3 samples)
- **Top-level shape:** object with `AlbionId` (`int`), `AlbionIdString` (`str`, e.g., `"T4_BUTTER"`, `"T8_2H_TOOL_SICKLE_AVALON"`, `"T8_BUTTER"`), `LocationId` (`int`, e.g., `2004`), `QualityLevel` (`int`), `Timescale` (`int`, observed `2` = 6-hour buckets), and `MarketHistories` (`list[dict]`).
- **Entry shape:** `ItemAmount` (`int`), `SilverAmount` (`int`, total **whole silver** for the bucket — e.g., `1` x `T8_2H_TOOL_SICKLE_AVALON` = `2876086` silver), `Timestamp` (`int`, **.NET ticks** = 100ns intervals since `0001-01-01T00:00:00Z`; verified `639334728000000000` -> `2026-12-21T18:00:00+00:00`).

### `goldprices.deduped`
- Zero messages arrived within 45s and 90s listening windows on `2026-12-21` (expected on infrequent 5-minute deduped stream). No fixture was fabricated; re-capture later with `scripts/probe_aodp.py nats --subjects goldprices.deduped --samples 2 --timeout 600` or alongside future `-i` captures.

### Direct `albiondata-client -i` HTTP (`tests/fixtures/http_marketorders_ingest.json` & `tests/fixtures/http_markethistories_ingest.json`)
Captured directly from `albiondata-client.exe -i "http://127.0.0.1:8080/..."` against live Albion Online (Europe) on `2026-12-21`:
- **`http_marketorders_ingest.json` (`POST /<SECRET>/marketorders.ingest`):**
  - Top-level wrapper object `{"Orders": [...]}`.
  - `LocationId` is **`str`** (e.g., `"1002"` Lymhurst).
  - **`UnitPriceSilver` is scaled by `10000`:** e.g., `T6_ARMOR_PLATE_HELL@3` `request` orders at `7387690000` (`738,769` silver), `7387680000` (`738,768` silver — exact 1-silver step = `10000`).
  - `Expires` is a naive ISO-8601 UTC string (e.g., `"2027-01-20T19:19:13.119382"`).
- **`http_markethistories_ingest.json` (`POST /<SECRET>/markethistories.ingest`):**
  - Sends `AlbionId` (`int`, e.g., `3787`) **WITHOUT `AlbionIdString`**! Stage 1 `items` table should store `albion_index` from `ao-bin-dumps/formatted/items.json` so Stage 2 can resolve `AlbionId -> unique_name`.
  - `LocationId` is **`str`** (`"1002"`), `QualityLevel` (`int`, `4`), `Timescale` (`0` = 1-hour buckets: `36,000,000,000` ticks between adjacent buckets).
  - Each `MarketHistories` entry has `ItemAmount` (`int`), `SilverAmount` (`int`, **scaled by `10000`** — e.g., `4` items = `36037680000` -> `3,603,768` total silver), and `Timestamp` (`.NET ticks`).

### Verified NATS vs HTTP `-i` Comparison Table

| Field / Behavior | AODP NATS (`aodp_nats`) | HTTP `-i` (`my_client`) |
| :--- | :--- | :--- |
| Market orders payload shape | Single order object | `{"Orders": [...]}` wrapper |
| `UnitPriceSilver` scale | **`1`** (already whole silver) | **`10000`** (divide by `10000`) |
| `SilverAmount` (history) scale | **`1`** (already whole silver) | **`10000`** (divide by `10000`) |
| `LocationId` wire type | `int` (e.g., `2004`) | `str` (e.g., `"1002"`, leading zeros preserved) |
| History item identifier | `AlbionId` + `AlbionIdString` | `AlbionId` only (needs `items.albion_index` lookup) |
| History `Timestamp` | `.NET ticks` (100ns since `0001-01-01Z`) | `.NET ticks` (100ns since `0001-01-01Z`) |
| Order `Expires` | Naive ISO-8601 UTC string | Naive ISO-8601 UTC string |
