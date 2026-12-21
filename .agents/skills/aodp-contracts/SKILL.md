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
- **`LocationId` is a string** with leading zeros (e.g., `"0007"` Thetford, `"1002"` Lymhurst, `"2004"` Bridgewatch, `"3003"` Black Market, `"3005"` Caerleon, `"4002"` Fort Sterling, `"5003"` Brecilien — verify full list from `world.txt`). **Store as `VARCHAR(32)`!**
- **`AuctionType`:** `"request"` = Buy order, `"offer"` = Sell order.
- **`QualityLevel`:** `1` Normal, `2` Good, `3` Outstanding, `4` Excellent, `5` Masterpiece.
- **`UnitPriceSilver`:** Historically scaled by `10000` in older raw game payloads (`11300000` -> `1130` silver), **but verified live on 2026-12-21 in Europe NATS `marketorders.deduped` to be already whole silver** — see Section 5 below before writing any scaling logic! (HTTP `-i` raw payload scaling remains to be verified once `albiondata-client` is captured via `scripts/probe_aodp.py http`.)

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
- **`UnitPriceSilver` scaling:** **Already whole silver** in live AODP NATS (`T4_BUTTER` buy orders observed at `111`, `100`, `68`, matching `markethistories.deduped` `SilverAmount / ItemAmount`: `390850 / 1232 ≈ 317`, `544 / 8 = 68`). Do **NOT** divide NATS `marketorders.deduped` `UnitPriceSilver` by `10000`! (HTTP `-i` raw payload scaling must still be verified once `albiondata-client` is captured via `scripts/probe_aodp.py http`.)
- **`LocationId` type:** arrives as **`int`** (e.g., `2004`) on NATS, even though HTTP upload JSON and `albiondata-client` use strings with leading zeros (e.g., `"0007"`). Stage 2 normalization must accept `int | str` and normalize to zero-padded `VARCHAR(32)` strings (e.g., `7` -> `"0007"`).

### `markethistories.deduped` (`tests/fixtures/nats_markethistories_deduped.json`, 3 samples)
- **Top-level shape:** object with `AlbionId` (`int`), `AlbionIdString` (`str`, e.g., `"T4_BUTTER"`, `"T8_2H_TOOL_SICKLE_AVALON"`, `"T8_BUTTER"`), `LocationId` (`int`, e.g., `2004`), `QualityLevel` (`int`), `Timescale` (`int`, observed `2` = 6-hour buckets), and `MarketHistories` (`list[dict]`).
- **Entry shape:** `ItemAmount` (`int`), `SilverAmount` (`int`, total **whole silver** for the bucket — e.g., `1` x `T8_2H_TOOL_SICKLE_AVALON` = `2876086` silver), `Timestamp` (`int`, **.NET ticks** = 100ns intervals since `0001-01-01T00:00:00Z`; verified `639334728000000000` -> `2026-12-21T18:00:00+00:00`).

### `goldprices.deduped`
- Zero messages arrived within 45s and 90s listening windows on `2026-12-21` (expected on infrequent 5-minute deduped stream). No fixture was fabricated; re-capture later with `scripts/probe_aodp.py nats --subjects goldprices.deduped --samples 2 --timeout 600` or alongside HTTP `-i` probing.
