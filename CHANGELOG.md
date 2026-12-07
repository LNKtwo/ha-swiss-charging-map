# Changelog

## 1.2.0 (2026-12-07)

- **New:** federal per-site GeoJSON (data.geo.admin.ch, keyless) as a
  supplementary site source. During the platform migration the OCPI
  Locations API carries only a subset of the former coverage (3240
  locations / 10 operators vs ~19 k charge points incl. Migrol and other
  missing operators) — the federal feed still lists 9236 sites and
  includes them. Federal-only sites appear on the map as anonymous
  markers (status/plugs/power from the popup; no operator/address is
  published there).
- **Fix:** site favorites pinned before v1.1.1 (legacy WFS ids) resolve
  again best-effort via the federal feed's EvseID index; single-station
  favorites likewise fall back to it.
- Note: operators absent from BOTH sources (e.g. mcharge/Coop) remain
  missing until their feed migrates — that is a data gap on the platform
  side, not in this integration.

## 1.1.2 (2026-12-07)

- **Fix:** the EVSE Status delta call failed with 400 Bad Request — the
  status endpoint rejects an `offset` parameter (it supports `date_from`
  and `limit` only; follow-up pages come via the Link header). The failure
  hit the first delta poll five minutes after a restart and made every
  radius marker and sensor flip to unavailable. Verified live: delta
  returns ~960 records per window.

## 1.1.1 (2026-12-07)

- **Fix:** the "cheapest price" sensor stayed unknown after the 1.1.0
  migration — the ad-hoc price fallback read prices from the federal
  GeoJSON popups, and the migrated popups no longer contain price values
  (0 of 9236 sites). Prices now come from the OCPI Tariffs API of the
  same platform (3200+ structured tariffs): the cheapest ENERGY component
  of a charge point's tariffs becomes price_kwh (CHF/kWh incl. VAT), the
  full published text (incl. time fees and restriction windows) stays in
  price. The legacy GeoJSON fallback remains as last resort and no longer
  overwrites structured prices.
## 1.1.0 (2026-12-07)

- **Fix:** ich-tanke-strom.ch retired its WFS/GeoServer when the platform
  moved to recharge-my-car.ch — the main domain now 301-redirects to the
  federal diemo map and the old Azure GeoServer host is gone. Radius maps
  went empty because every station fetch failed ("unreachable"). The
  integration now uses the official successor REST API
  (https://api.emobility-prod.prometheon.bfe.admin.ch/ocpi/, public, no
  auth; documented in SFOE/ichtankestrom_Documentation).
- **New fetch architecture:** one shared full-Switzerland dataset in
  hass.data — full Locations sync on first refresh (~3240 locations /
  ~12k charge points across 4 pages), then a small EVSE-status delta per
  poll and a Locations delta (date_from with 24 h overlap) every 6 hours.
  The radius coordinator and all favorite coordinators consume the same
  store.
- **Data mapping:** OCPI statuses map onto the four pipeline statuses
  (AVAILABLE -> Available, CHARGING/BLOCKED/RESERVED -> Occupied,
  INOPERATIVE/OUTOFORDER -> OutOfService, else Unknown); OCPI connector
  standards map to the established plug labels (Type 2 Outlet,
  CCS Combo 2 Plug (Cable Attached), CHAdeMO, ...); power is the strongest
  connector max_electric_power (fallback U*I*phases); ChargingStationId is
  now "COUNTRY/PARTY/LocationID".
- **Migration notes:** station entity ids are keyed by EvseID now (the old
  opaque WFS feature ids are gone, so geo_location entities are recreated
  once). Site favorites pinned before v1.1.0 reference legacy WFS ids —
  they resolve best-effort; re-pin once if one reports missing. Station
  favorites (EvseID) keep working unchanged.
- Price layers (BFE ad-hoc + optional Chargeprice), filters, grouping and
  opening-times logic are unchanged.

## 1.0.3 (2026-10-28)

- **Fix:** charge points published twice by different data feeds (same
  EvseID, e.g. Mall of Switzerland via MOVE and Energie 360°) are no longer
  shown twice, and the copy with live status wins over the one reporting
  "Unknown". Affected the map counts, single and site favorites, and site
  resolution during setup.

## 1.0.2 (2026-10-28)

- **New:** the "cheapest price" sensor works without an API key — it falls
  back to the energy component of the BFE ad-hoc atlas price (e.g. 0.49 from
  "0.49 CHF/kWh + 0.25 CHF/Min (> 1h)"). Attributes `price_source`
  (`chargeprice` / `bfe`) and `price_text` (full published price) show where
  the value comes from and any time or session fees it excludes.
- **New:** map markers expose `price_kwh`, the atlas price as a number.
- **New:** the Chargeprice API key, currency and match radius can be set or
  changed in the integration's Configure dialog — no need to re-add the entry.

## 1.0.1 (2026-10-28)

- **Fix:** Chargeprice prices are now kept per search area — with several
  radius entries, only the first entry's area used to get prices.
- **Fix:** a tariff without any price no longer aborts the whole Chargeprice
  refresh (`ValueError` in the tariff summary).
- **Fix:** a single HTTP 429 no longer disables the Chargeprice layer until
  Home Assistant restarts; it now retries in the next batch window.
- **Fix:** Chargeprice coverage grows over time — each hourly batch prices the
  nearest stations that are still unpriced or stale, instead of re-pricing
  the same first 30 stations forever.
- **Fix:** Chargeprice requests now use a timeout, so a hanging API can no
  longer stall the availability refresh.
- **Fix:** the distance fallback for joining Chargeprice prices was never
  used; it now matches stations within the configured match radius.
- **Fix:** "Cheapest price" sensor attributes `station`, `distance_km` and
  `max_power_kw` were always empty; its unit follows the configured currency.

## 1.0.0 (2026-10-27)

Initial release.

- Live availability of ~19,000 Swiss public charge points from the official
  ich-tanke-strom.ch platform (BFE / EnergieSchweiz / swisstopo) — radius
  overview with map markers, favorite station/site pinning, live filters
  (minimum power, plug type, status, operator). Based on
  [prusuino/ha_swiss_charging_stations](https://github.com/prusuino/ha_swiss_charging_stations)
  v1.11.0 (MIT).
- **New:** optional Chargeprice price layer — structured min/max CHF/kWh per
  station (marker attributes) and a "cheapest charger in radius" sensor.
  Needs a free Chargeprice API key (demo access, non-commercial); without a
  key the integration runs exactly like upstream, including the BFE ad-hoc
  price atlas (prices.py, no key required).
- Integration renamed: domain `ich_tanke_strom` → `swiss_charging_map`.
