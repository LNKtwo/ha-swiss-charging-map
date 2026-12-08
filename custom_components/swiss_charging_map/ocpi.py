"""SFOE OCPI data layer for the Swiss charging-point platform.

The former source — the ich-tanke-strom WFS/GeoServer hosted on an Azure VM
(ich-tanke-strom.switzerlandnorth.cloudapp.azure.com:8080) — was retired when
the platform moved to recharge-my-car.ch (SFOE/UVEK). ich-tanke-strom.ch now
only 301-redirects to the new federal map, so the old WFS queries fail with
connection errors and every station entity goes unavailable.

This module talks to the official successor API:

    https://api.emobility-prod.prometheon.bfe.admin.ch/ocpi/

Public, no authentication, CORS enabled. Documented at
https://github.com/SFOE/ichtankestrom_Documentation ("How to query the
ich-tanke-strom.ch API", applies from December 2026).

Fetch strategy (see OcpiStore in coordinator.py):
* One full sync over the paginated Locations API (~3240 locations, 4 pages
  of ~2.9 MB) — includes per-EVSE status, so it seeds everything.
* Every poll: EVSE Status API delta since the last poll (small payloads).
* Every few hours: Locations delta (date_from, 24-48 h overlap) to pick up
  structural changes (new/changed/relocated charge points).

The parsing helpers are deliberately Home-Assistant-free so they can be
exercised offline.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone

import gzip
import json
import re

from .const import (
    FEDERAL_GEOJSON_URL,
    LOCATIONS_API_URL,
    PAGE_LIMIT,
    STATUS_API_URL,
    STATUS_MAP,
    STATUS_PAGE_LIMIT,
    TARIFFS_API_URL,
)

_LOGGER = __import__("logging").getLogger(__name__)

OCPI_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

_REQUEST_CONCURRENCY = 4
_MAX_STATUS_PAGES = 12


_FEDERAL_TABLE_RE = re.compile(r'<table class="evse-overview (status-[a-z]+)">.*?<td>(.*?)</td>', re.S)
_FEDERAL_TAG_RE = re.compile(r"<[^>]+>")
_FEDERAL_KW_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*kW", re.I)
_FEDERAL_STATION_IDS_RE = re.compile(r'stationids=([^"&]+)')
_FEDERAL_STATUS_CLASS_MAP = {
    "status-available": "Available",
    "status-occupied": "Occupied",
    "status-outofservice": "OutOfService",
    "status-unavailable": "Unknown",
    "status-unknown": "Unknown",
}


def _plug_label_from_popup(text: str | None) -> str | None:
    """German popup connector text ('Steckdose Typ 2', 'CCS', 'CHAdeMO')
    -> the established plug labels."""
    raw = (text or "").strip()
    t = raw.lower()
    if not t:
        return None
    if "ccs" in t:
        return "CCS Combo 2 Plug (Cable Attached)"
    if "chademo" in t:
        return "CHAdeMO"
    if "tesla" in t:
        return "Tesla Connector"
    if ("typ 2" in t or "type 2" in t) and ("steckdose" in t or "outlet" in t or "socket" in t):
        return "Type 2 Outlet"
    if "typ 2" in t or "type 2" in t:
        return "Type 2 Connector (Cable Attached)"
    if "typ 1" in t or "type 1" in t:
        return "Type 1 Connector (Cable Attached)"
    if "typ j" in t or "type j" in t or "t13" in t:
        return "Type J Swiss Standard"
    return raw[:40] or None


def _kw_from_popup(text: str | None) -> float:
    match = _FEDERAL_KW_RE.search(text or "")
    if not match:
        return 0.0
    try:
        return float(match.group(1).replace(",", "."))
    except ValueError:
        return 0.0


def parse_federal_feature(feature: dict) -> dict | None:
    """One federal GeoJSON feature -> a site with connector summary parsed
    from the popup HTML (status per table class, plug label + kW per cell).
    The popups carry no operator/name/address — such sites are anonymous
    supplements to the OCPI dataset."""
    props = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    coords = geometry.get("coordinates") or [None, None]
    description = props.get("description") or ""
    evse_ids = federal_evse_ids(feature)
    location_id = props.get("location_id") or (evse_ids[0] if evse_ids else None)
    if not location_id or not coords or len(coords) < 2 or coords[0] is None:
        return None
    connectors = []
    for match in _FEDERAL_TABLE_RE.finditer(description):
        status = _FEDERAL_STATUS_CLASS_MAP.get(match.group(1), "Unknown")
        inner = _FEDERAL_TAG_RE.sub(" ", match.group(2))
        inner = " ".join(inner.split())
        plug = _plug_label_from_popup(_FEDERAL_KW_RE.sub("", inner))
        connectors.append({"status": status, "plug": plug, "power_kw": _kw_from_popup(inner)})
    if not connectors:
        return None
    plugs = sorted({c["plug"] for c in connectors if c["plug"]})
    power = max((c["power_kw"] for c in connectors), default=0.0)
    status = STATUS_MAP.get(str(props.get("Availability") or "").upper())
    if not status:
        statuses = {c["status"] for c in connectors}
        status = "Available" if "Available" in statuses else ("Occupied" if "Occupied" in statuses else "Unknown")
    return {
        "location_id": str(location_id),
        "latitude": float(coords[0]),
        "longitude": float(coords[1]),
        "status": status,
        "power_kw": power,
        "plugs": plugs,
        "connectors": connectors,
        "evse_ids": evse_ids,
    }


def federal_evse_ids(feature: dict) -> list[str]:
    props = feature.get("properties") or {}
    # The popup's feedback link enumerates the site's EvseIDs as one
    # comma-joined string — split it, or every consumer only ever sees a
    # single bogus "id1,id2,..." token.
    out: list[str] = []
    for chunk in _FEDERAL_STATION_IDS_RE.findall(props.get("description") or ""):
        for part in chunk.split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    a = max(0.0, min(1.0, a))
    return 2 * r * math.asin(math.sqrt(a))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def location_key(loc: dict) -> tuple[str, str, str]:
    return (
        (loc.get("country_code") or "").upper(),
        (loc.get("party_id") or "").upper(),
        str(loc.get("id") or ""),
    )


def _clean(value) -> str | None:
    """The feed is CPO-supplied and full of stray tabs/double spaces
    (observed live: address fields like 'Luegetenstrasse 5\\t')."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def plug_types_for_connectors(connectors: list) -> list[str]:
    """Map OCPI connector standards to the user-facing plug labels this
    integration has always used (const.KNOWN_PLUG_TYPES). Unknown standards
    pass through as raw strings so they stay visible and filterable."""
    out: set[str] = set()
    for conn in connectors or []:
        conn = conn or {}
        std = str(conn.get("standard") or "").upper()
        fmt = str(conn.get("format") or "").upper()
        if std == "IEC_62196_T2_COMBO":
            out.add("CCS Combo 2 Plug (Cable Attached)")
        elif std == "IEC_62196_T1_COMBO":
            out.add("CCS Combo 1 Plug (Cable Attached)")
        elif std == "IEC_62196_T2":
            out.add("Type 2 Outlet" if fmt == "SOCKET" else "Type 2 Connector (Cable Attached)")
        elif std == "IEC_62196_T1":
            out.add("Type 1 Connector (Cable Attached)")
        elif std in ("CHA_DEMO", "CHADEMO"):
            out.add("CHAdeMO")
        elif std.startswith("TESLA"):
            out.add("Tesla Connector")
        elif std in ("TYPE_J", "T13", "TYPE_J_SWISS", "IEC_62196_TYPE_J"):
            out.add("Type J Swiss Standard")
        elif std:
            out.add(str(conn.get("standard")))
    return sorted(out)


def power_kw_for_connectors(connectors: list) -> float:
    best = 0.0
    for conn in connectors or []:
        conn = conn or {}
        power = conn.get("max_electric_power")
        if not power:
            voltage = conn.get("max_voltage") or 0
            amps = conn.get("max_amperage") or 0
            power_type = str(conn.get("power_type") or "").upper()
            phases = 3 if power_type == "AC_3_PHASE" else (2 if power_type == "AC_2_PHASE" else 1)
            power = float(voltage) * float(amps) * phases
        try:
            best = max(best, float(power))
        except (TypeError, ValueError):
            continue
    return round(best / 1000.0, 1)


def opening_times_from_ocpi(loc: dict) -> list:
    """OCPI opening_times -> the legacy schedule shape this integration
    evaluates (is_open_now/weekly_opening_periods expect
    [{"on": "Saturday", "Period": [{"begin": "07:30", "end": "20:00"}]}]).
    24/7 sites return [] — callers key off the separate open_24h flag."""
    ot = loc.get("opening_times") or {}
    if not isinstance(ot, dict) or ot.get("twentyfourseven"):
        return []
    result: list = []
    for regular in ot.get("regular_hours") or []:
        if not isinstance(regular, dict):
            continue
        weekday = regular.get("weekday")
        if not isinstance(weekday, int) or not 1 <= weekday <= 7:
            continue
        day = OCPI_WEEKDAYS[weekday - 1]
        for period in regular.get("period") or []:
            if not isinstance(period, dict):
                continue
            begin = period.get("open") or period.get("begin")
            end = period.get("close") or period.get("end")
            if not begin or not end:
                continue
            result.append({"on": day, "Period": [{"begin": str(begin)[:5], "end": str(end)[:5]}]})
    return result


def energy_price_kwh(tariff: dict) -> float | None:
    """Cheapest ENERGY component of a tariff (CHF/kWh incl. VAT) — the
    'starting at' figure the cheapest-price sensor is about."""
    best = None
    for element in tariff.get("elements") or []:
        for pc in element.get("price_components") or []:
            if pc.get("type") != "ENERGY" or pc.get("price") is None:
                continue
            try:
                value = float(pc["price"])
            except (TypeError, ValueError):
                continue
            best = value if best is None else min(best, value)
    return best


def price_text_for_tariff(tariff: dict, kwh: float) -> str:
    """Human price text in the legacy ad-hoc style, e.g.
    '0.50 CHF/kWh + 4.44 CHF/h (08:00-20:00)'. OCPI TIME step_size is
    minutes (observed live: 4.44 CHF, step_size 60, restricted 08:00-20:00)."""
    currency = tariff.get("currency") or "CHF"
    text = f"{kwh:.2f} {currency}/kWh"
    extras: list[str] = []
    for element in tariff.get("elements") or []:
        time_comp = next(
            (pc for pc in element.get("price_components") or [] if pc.get("type") == "TIME"),
            None,
        )
        if not time_comp or not time_comp.get("price"):
            continue
        step = time_comp.get("step_size") or 60
        try:
            step = int(step)
        except (TypeError, ValueError):
            step = 60
        price = time_comp.get("price")
        if step == 60:
            unit = "h"
        elif step == 1:
            unit = "min"
        else:
            price = round(float(price) / step * 60, 2)
            unit = "h"
        restrictions = element.get("restrictions") or {}
        window = ""
        if restrictions.get("start_time") and restrictions.get("end_time"):
            window = f" ({restrictions['start_time']}-{restrictions['end_time']})"
        extras.append(f"+ {price} {currency}/{unit}{window}")
    if extras:
        text += " " + " ".join(extras[:2])
    return text


def parse_location(loc: dict, lat: float | None = None, lon: float | None = None, tariffs: dict | None = None) -> list[dict]:
    """One OCPI location -> one station dict per EVSE, matching the exact
    station contract the rest of the integration consumes (keys verified
    against _parse_station of the WFS era)."""
    coords = loc.get("coordinates") or {}
    try:
        station_lat = float(coords.get("latitude"))
        station_lon = float(coords.get("longitude"))
    except (TypeError, ValueError):
        return []
    if not loc.get("publish", True):
        return []

    name = _clean(loc.get("name"))
    street = _clean(loc.get("address"))
    city = _clean(loc.get("city"))
    postal_code = _clean(loc.get("postal_code"))
    operator_raw = loc.get("operator")
    if isinstance(operator_raw, dict):
        details = operator_raw.get("business_details") or {}
        operator = _clean(details.get("name")) or _clean(operator_raw.get("name"))
    else:
        operator = _clean(operator_raw)
    open_24h = bool((loc.get("opening_times") or {}).get("twentyfourseven"))
    opening_times = [] if open_24h else opening_times_from_ocpi(loc)
    distance_km = (
        round(haversine_km(lat, lon, station_lat, station_lon), 2) if lat is not None and lon is not None else None
    )
    cc = (loc.get("country_code") or "").upper()
    party = (loc.get("party_id") or "").upper()
    site_ref = f"{cc}/{party}/{loc.get('id')}"

    stations: list[dict] = []
    for evse in loc.get("evses") or []:
        evse = evse or {}
        connectors = evse.get("connectors") or []
        evse_id = evse.get("evse_id") or evse.get("uid")
        if not evse_id:
            continue
        best_kwh = None
        best_tariff = None
        tariff_ids = sorted({tid for c in connectors for tid in (c.get("tariff_ids") or [])})
        for tid in tariff_ids:
            tariff = (tariffs or {}).get((cc, party, tid))
            if not tariff:
                continue
            kwh = energy_price_kwh(tariff)
            if kwh is not None and (best_kwh is None or kwh < best_kwh):
                best_kwh, best_tariff = kwh, tariff
        stations.append(
            {
                "id": evse_id,
                "evse_id": evse_id,
                "charging_station_id": site_ref,
                "latitude": station_lat,
                "longitude": station_lon,
                "distance_km": distance_km,
                "status": STATUS_MAP.get(str(evse.get("status") or "").upper(), "Unknown"),
                "power_kw": power_kw_for_connectors(connectors),
                "plugs": plug_types_for_connectors(connectors),
                "operator": operator,
                "station_name": name,
                "street": street,
                "city": city,
                "postal_code": postal_code,
                "last_update": evse.get("last_updated"),
                "open_24h": open_24h,
                "opening_times": opening_times,
                "payment_options": [],
                "renewable_energy": None,
                "accessibility": evse.get("capabilities") or [],
                "price": price_text_for_tariff(best_tariff, best_kwh) if best_kwh is not None else None,
                "price_kwh": round(best_kwh, 4) if best_kwh is not None else None,
                "price_currency": (best_tariff.get("currency") if best_tariff else None) or "CHF",
                "price_provider": "SFOE OCPI" if best_kwh is not None else None,
            }
        )
    return stations


async def _get_json(session, url: str, params: dict | None = None, timeout: int = 60):
    async with session.get(url, params=params, timeout=timeout) as resp:
        resp.raise_for_status()
        headers = {k.lower(): v for k, v in resp.headers.items()}
        data = await resp.json(content_type=None)
    if not isinstance(data, dict) or "data" not in data:
        raise ValueError(f"Unexpected OCPI payload from {url}")
    return data.get("data"), headers


async def fetch_all_locations(session) -> list[dict]:
    """All published locations, pages fetched in parallel after page 1
    (X-Total-Count is known then; the official docs recommend exactly this
    'parallel paging' pattern)."""
    data, headers = await _get_json(session, LOCATIONS_API_URL, {"limit": PAGE_LIMIT})
    locations: list = list(data or [])
    try:
        total = int(headers.get("x-total-count") or len(locations))
    except ValueError:
        total = len(locations)
    if total <= len(locations):
        return locations
    offsets = range(len(locations), total, PAGE_LIMIT)
    chunks = await asyncio.gather(
        *(_get_json(session, LOCATIONS_API_URL, {"offset": o, "limit": PAGE_LIMIT}) for o in offsets),
        return_exceptions=True,
    )
    for chunk in chunks:
        if isinstance(chunk, BaseException):
            raise chunk
        locations.extend(chunk[0] or [])
    _LOGGER.debug("OCPI full sync: %s locations (%s announced)", len(locations), total)
    return locations


async def fetch_locations_delta(session, date_from: datetime) -> list[dict]:
    """Locations changed since date_from (use a 24-48 h overlap per the
    official docs — CPOs may deliver late with their original last_updated)."""
    locations: list = []
    offset = 0
    for _page in range(_MAX_STATUS_PAGES + 1):
        data, headers = await _get_json(
            session,
            LOCATIONS_API_URL,
            {"date_from": date_from.strftime("%Y-%m-%dT%H:%M:%SZ"), "offset": offset, "limit": PAGE_LIMIT},
        )
        locations.extend(data or [])
        if not headers.get("link"):
            break
        offset += PAGE_LIMIT
    return locations


async def fetch_status_since(session, date_from: datetime) -> list[dict]:
    """EVSE status records received since date_from:
    [{country_code, party_id, location_id, evse_uid, status, last_updated}]

    The status endpoint supports date_from + limit only — an offset
    parameter is rejected with 400 Bad Request (verified live 2026-12-07).
    Follow-up pages come via the Link header; the loop also stops when a
    page is empty."""
    statuses: list = []
    url = STATUS_API_URL
    params: dict | None = {
        "date_from": date_from.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": STATUS_PAGE_LIMIT,
    }
    for _page in range(_MAX_STATUS_PAGES):
        data, headers = await _get_json(session, url, params)
        batch = data or []
        statuses.extend(batch)
        link = headers.get("link") or ""
        if not batch:
            break
        if "<" in link and ">" in link:
            url = link.split("<")[1].split(">")[0]
            params = None
        else:
            break
    return statuses


async def fetch_all_tariffs(session) -> list[dict]:
    """All tariffs, paged like locations (limited to 1000 per page)."""
    data, headers = await _get_json(session, TARIFFS_API_URL, {"limit": PAGE_LIMIT})
    tariffs: list = list(data or [])
    try:
        total = int(headers.get("x-total-count") or len(tariffs))
    except ValueError:
        total = len(tariffs)
    if total <= len(tariffs):
        return tariffs
    offsets = range(len(tariffs), total, PAGE_LIMIT)
    chunks = await asyncio.gather(
        *(_get_json(session, TARIFFS_API_URL, {"offset": o, "limit": PAGE_LIMIT}) for o in offsets),
        return_exceptions=True,
    )
    for chunk in chunks:
        if isinstance(chunk, BaseException):
            raise chunk
        tariffs.extend(chunk[0] or [])
    return tariffs


def tariff_key(tariff: dict) -> tuple[str, str, str]:
    return (
        (tariff.get("country_code") or "").upper(),
        (tariff.get("party_id") or "").upper(),
        str(tariff.get("id") or ""),
    )


async def fetch_federal_geojson(session) -> dict:
    """The federal per-site FeatureCollection (~820 KB gzipped, updated every
    30-60 s). Plain GeoJSON — no OCPI wrapper. Decompressed manually when a
    proxy strips the Content-Encoding header."""
    async with session.get(FEDERAL_GEOJSON_URL, timeout=60) as resp:
        resp.raise_for_status()
        raw = await resp.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


async def fetch_single_location(session, country_code: str, party_id: str, location_id: str) -> dict | None:
    try:
        data, _headers = await _get_json(
            session,
            f"{LOCATIONS_API_URL}/{country_code}/{party_id}/{location_id}",
            timeout=30,
        )
    except Exception as err:  # noqa: BLE001 - caller handles "not found" vs outage
        raise
    if not isinstance(data, dict):
        return None
    return data


def status_delta_window(last_status_at: datetime | None) -> datetime:
    """date_from for the next status poll: anchor minus a small overlap so
    records received exactly at the boundary are not missed."""
    anchor = last_status_at or (utc_now() - timedelta(minutes=10))
    return anchor - timedelta(seconds=120)
