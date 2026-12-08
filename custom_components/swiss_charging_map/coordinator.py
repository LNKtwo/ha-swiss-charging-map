"""DataUpdateCoordinator for charging stations from the SFOE OCPI API
(recharge-my-car.ch, formerly ich-tanke-strom.ch).

The old Azure WFS/GeoServer was retired with the platform migration to
recharge-my-car.ch (the main domain 301-redirects to the federal diemo map
and the GeoServer host is gone). Since v1.1.0 this integration uses the
official successor REST API:

    https://api.emobility-prod.prometheon.bfe.admin.ch/ocpi/

Public, unauthenticated, documented at
https://github.com/SFOE/ichtankestrom_Documentation. Fetch strategy:
full sync on first refresh, small status deltas per poll, locations delta
every few hours — all against one shared full-Switzerland store in
hass.data (see OcpiStore).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_MIN_POWER_KW,
    CONF_OPERATOR,
    CONF_PLUG_TYPE,
    CONF_RADIUS_KM,
    CONF_STATION_ID,
    CONF_STATION_LOCATION_EVSE_IDS,
    CONF_STATION_LOCATION_ID,
    CONF_STATUS,
    DEFAULT_MIN_POWER_KW,
    FEDERAL_ID_PREFIX,
    STATUS_MAP,
    DOMAIN,
    FETCH_TIMEOUT_SECONDS,
    FILTER_ALL,
    KM_PER_DEGREE,
    KNOWN_PLUG_TYPES,
    LOCATIONS_OVERLAP_HOURS,
    LOCATIONS_RESYNC_HOURS,
    MIN_STORE_REFRESH_SECONDS,
    TARIFFS_API_URL,
    STATUS_AVAILABLE,
    STATUS_OCCUPIED,
    UPDATE_INTERVAL_MINUTES,
)
from .chargeprice import get_chargeprice_cache
from .const import (
    CONF_CHARGEPRICE_API_KEY,
    CONF_CHARGEPRICE_CURRENCY,
    CONF_PRICE_MATCH_RADIUS_M,
    DEFAULT_CHARGEPRICE_CURRENCY,
    DEFAULT_PRICE_MATCH_RADIUS_M,
)
from .ocpi import (
    fetch_all_locations,
    fetch_all_tariffs,
    fetch_federal_geojson,
    fetch_single_location,
    fetch_status_since,
    federal_evse_ids,
    haversine_km,
    location_key,
    parse_federal_feature,
    parse_location,
    status_delta_window,
    tariff_key,
    utc_now,
)
from .prices import annotate_prices, get_price_cache

_LOGGER = logging.getLogger(__name__)


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _keeps_existing(existing: dict | None, new: dict) -> bool:
    """Whether to keep an already collected record over a new one with the
    same EvseID. Some charge points are published twice by different feeds
    (observed 2026-10-28 at Mall of Switzerland: once by MOVE with live
    status, once via Energie 360° with "Unknown") — the live one must win."""
    if existing is None:
        return False
    return existing["status"] != "Unknown" or new["status"] == "Unknown"


class OcpiStore:
    """Shared full-Switzerland OCPI dataset, kept in hass.data[DOMAIN] so
    the radius coordinator and all favorite coordinators consume one
    synchronized copy instead of each refetching the country.

    Lifecycle: full Locations sync on first use (~3240 locations, ~9 MB
    across 4 pages), then an EVSE-status delta per poll and a Locations
    delta every few hours. Status deltas are anchored to the last poll
    time with a small overlap so nothing falls between two polls."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.locations: dict[tuple[str, str, str], dict] = {}
        self.stations: dict[str, dict] = {}
        self.tariffs: dict[tuple[str, str, str], dict] = {}
        # Federal per-site supplement (operators the OCPI API does not list
        # yet during the platform migration) — best-effort, never fatal.
        self.federal_features: list = []
        self.federal_features_by_lid: dict[str, dict] = {}
        self.federal_by_evse: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._last_refresh: datetime | None = None
        self._status_at: datetime | None = None
        self._delta_at: datetime | None = None
        self._tariffs_at: datetime | None = None

    def get_station(self, evse_id: str) -> dict | None:
        station = self.stations.get(evse_id)
        if station is not None:
            return dict(station)
        # Federal supplement fallback (favorite pins from the migration era)
        # Search results and favorite pins carry a "federal:" namespace
        # prefix that never exists in self.stations or federal_by_evse —
        # strip it so both raw EvseIDs and prefixed site ids resolve.
        raw = evse_id
        if raw.startswith(FEDERAL_ID_PREFIX):
            raw = raw[len(FEDERAL_ID_PREFIX):]
        lid = self.federal_by_evse.get(raw)
        if lid is None and raw in self.federal_features_by_lid:
            lid = raw
        feature = self.federal_features_by_lid.get(lid) if lid else None
        if not feature:
            return None
        site = parse_federal_feature(feature)
        if site is None:
            return None
        plugs = site["plugs"]
        return {
            "id": evse_id,
            "evse_id": raw,
            "charging_station_id": lid,
            "latitude": site["latitude"],
            "longitude": site["longitude"],
            "distance_km": None,
            "status": site["status"],
            "power_kw": site["power_kw"],
            "plugs": plugs,
            "operator": None,
            "station_name": None,
            "street": None,
            "city": None,
            "postal_code": None,
            "last_update": None,
            "open_24h": None,
            "opening_times": [],
            "payment_options": [],
            "renewable_energy": None,
            "accessibility": [],
            "price": None,
            "price_kwh": None,
            "price_currency": None,
            "price_provider": None,
        }

    def stations_in_radius(self, lat: float, lon: float, radius_km: float) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for st in self.stations.values():
            slat, slon = st.get("latitude"), st.get("longitude")
            if slat is None or slon is None:
                continue
            distance = haversine_km(lat, lon, slat, slon)
            if distance > radius_km:
                continue
            s = dict(st)
            s["distance_km"] = round(distance, 2)
            out[s["id"]] = s
        # Federal-only sites: operators the OCPI API does not list yet.
        # Skipped when the OCPI dataset already covers the site (any of its
        # EvseIDs present) so nothing appears twice.
        for feature in self.federal_features:
            coords = (feature.get("geometry") or {}).get("coordinates") or [None, None]
            flon, flat = coords[0], coords[1]
            if flon is None or flat is None:
                continue
            distance = haversine_km(lat, lon, flat, flon)
            if distance > radius_km:
                continue
            if any(eid in self.stations for eid in federal_evse_ids(feature)):
                continue
            site = parse_federal_feature(feature)
            if site is None:
                continue
            sid = "federal:" + site["location_id"]
            out[sid] = {
                "id": sid,
                "evse_id": sid,
                "charging_station_id": sid,
                "latitude": site["latitude"],
                "longitude": site["longitude"],
                "distance_km": round(distance, 2),
                "status": site["status"],
                "power_kw": site["power_kw"],
                "plugs": site["plugs"],
                "operator": None,
                "station_name": None,
                "street": None,
                "city": None,
                "postal_code": None,
                "last_update": None,
                "open_24h": None,
                "opening_times": [],
                "payment_options": [],
                "renewable_energy": None,
                "accessibility": [],
                "price": None,
                "price_kwh": None,
                "price_currency": None,
                "price_provider": None,
            }
        return out

    async def async_refresh(self) -> None:
        async with self._lock:
            now = utc_now()
            if self._last_refresh and now - self._last_refresh < timedelta(seconds=MIN_STORE_REFRESH_SECONDS):
                return
            session = async_get_clientsession(self.hass)
            try:
                if not self.locations:
                    await self._full_sync(session, now)
                else:
                    await self._delta_sync(session, now)
            except Exception:
                # keep the previous anchor on failure so the next retry
                # re-covers the gap (overlap eats into it either way)
                raise
            await self._async_refresh_federal(session)
            self._last_refresh = now

    async def _async_refresh_federal(self, session) -> None:
        """Refresh the federal per-site GeoJSON supplement (best-effort: a
        failure here must never break the OCPI refresh)."""
        try:
            collection = await fetch_federal_geojson(session)
        except Exception:
            _LOGGER.warning("Federal GeoJSON supplement failed — continuing without it", exc_info=True)
            return
        features = collection.get("features") or []
        self.federal_features = features
        self.federal_features_by_lid = {}
        self.federal_by_evse = {}
        for feature in features:
            lid = str((feature.get("properties") or {}).get("location_id") or "")
            if not lid:
                continue
            self.federal_features_by_lid[lid] = feature
            for evse_id in federal_evse_ids(feature):
                self.federal_by_evse.setdefault(evse_id, lid)
        _LOGGER.debug("Federal supplement: %s sites", len(self.federal_features_by_lid))

    async def _full_sync(self, session, now: datetime) -> None:
        tariffs = await fetch_all_tariffs(session)
        self.tariffs = {tariff_key(t): t for t in tariffs if isinstance(t, dict)}
        self._tariffs_at = now
        locations = await fetch_all_locations(session)
        self._apply_locations(locations, reset=True)
        self._status_at = now
        self._delta_at = now
        _LOGGER.info(
            "OCPI full sync complete: %s locations, %s charge points, %s tariffs",
            len(self.locations), len(self.stations), len(self.tariffs),
        )

    async def _delta_sync(self, session, now: datetime) -> None:
        since = status_delta_window(self._status_at)
        records = await fetch_status_since(session, since)
        unknown_seen = False
        for rec in records or []:
            key = (
                (rec.get("country_code") or "").upper(),
                (rec.get("party_id") or "").upper(),
                str(rec.get("location_id") or ""),
            )
            loc = self.locations.get(key)
            if loc is None:
                unknown_seen = True
                continue
            for evse in loc.get("evses") or []:
                if evse.get("uid") == rec.get("evse_uid") or evse.get("evse_id") == rec.get("evse_uid"):
                    evse["status"] = rec.get("status")
                    evse["last_updated"] = rec.get("last_updated")
                    station = self.stations.get(evse.get("evse_id") or "")
                    if station is not None:
                        station["status"] = STATUS_MAP.get(str(rec.get("status") or "").upper(), "Unknown")
                        station["last_update"] = rec.get("last_updated")
        if self._status_at is not None:
            self._status_at = max(self._status_at, now - timedelta(seconds=5))
        if unknown_seen or now - self._delta_at >= timedelta(hours=LOCATIONS_RESYNC_HOURS):
            anchor = self._delta_at or now
            df = anchor - timedelta(hours=LOCATIONS_OVERLAP_HOURS)
            changed = await fetch_locations_delta(session, df)
            if changed:
                self._apply_locations(changed, reset=False)
            self._delta_at = now
            if unknown_seen:
                _LOGGER.debug("Status delta referenced unknown locations — locations delta applied")
        if self._tariffs_at is None or now - self._tariffs_at >= timedelta(hours=LOCATIONS_RESYNC_HOURS):
            tariffs = await fetch_all_tariffs(session)
            self.tariffs = {tariff_key(t): t for t in tariffs if isinstance(t, dict)}
            self._tariffs_at = now
            self._apply_locations(list(self.locations.values()), reset=False)
            _LOGGER.debug("Tariff refresh applied to %s locations", len(self.locations))

    def _apply_locations(self, locations: list, reset: bool) -> None:
        if reset:
            self.locations.clear()
            self.stations.clear()
        for loc in locations:
            if not isinstance(loc, dict):
                continue
            key = location_key(loc)
            if not key[2]:
                continue
            self.locations[key] = loc
            for st in parse_location(loc, tariffs=self.tariffs):
                existing = self.stations.get(st["evse_id"])
                if existing is not None and _keeps_existing(existing, st):
                    continue
                self.stations[st["evse_id"]] = st


def _get_store(hass: HomeAssistant) -> OcpiStore:
    bucket = hass.data.setdefault(DOMAIN, {})
    store = bucket.get("ocpi_store")
    if store is None:
        store = OcpiStore(hass)
        bucket["ocpi_store"] = store
    return store


def _legacy_or_store_station(hass: HomeAssistant, legacy_id: str) -> dict | None:
    """Old WFS-era ChargingStationIds occasionally equal an EvseID
    (aggregators echo their own id). Those still resolve via the store."""
    return _get_store(hass).get_station(legacy_id)


def group_by_location(stations: dict[str, dict]) -> dict[str, dict]:
    """Group EVSE-level station dicts by their physical site — many real
    charging sites have several connectors that all sit at identical GPS
    coordinates, so treating each one as its own map marker/entity produces
    stacked, indistinguishable results.

    Primary key is the API's ChargingStationId. That alone isn't enough
    though — verified against live data on 2026-07-17, two distinct cases
    still split one physical site into several groups: (1) several smaller
    operators (Tesla, various e-mobility CH aggregator IDs, MOVE/CCC) report
    no shared site ID at all, each connector echoing its own EvseID back as
    its ChargingStationId; (2) some operators (e.g. Migros/Migrol — reported
    by a user: "Migros | Möhlin 1" / "Migros | Möhlin 2") give each pole at
    one site its own real, distinct ChargingStationId. Both cases are caught
    by a second pass: any of the primary groups that share the same
    operator + street + postal_code + city get merged together. Groups whose
    key is unique already (the common case — GOFAST, Shell evpass, Migrol,
    Lidl, Energie 360°, ... — one real shared ChargingStationId, nothing else
    at that address+operator) pass through untouched, keeping their real
    ChargingStationId as location_id.

    Returns one summary dict per location: connector list plus aggregated
    count/availability, keyed by charging_station_id — or, for a merged
    group, a synthetic addr_<hash> id (flagged is_synthetic: True, since
    no single ChargingStationId covers the merged group anymore; see
    async_fetch_stations_by_evse_ids). In the OCPI era ChargingStationId is
    "COUNTRY/PARTY/LocationID" — single-object lookups split it back apart."""

    groups: dict[str, dict] = {}
    for evse_id, s in stations.items():
        location_id = s.get("charging_station_id") or evse_id
        groups.setdefault(location_id, {"location_id": location_id, "connectors": {}})["connectors"][evse_id] = s

    merged: dict[str, dict] = {}
    by_key: dict[tuple[str, str], list[dict]] = {}
    for location_id, g in groups.items():
        first = next(iter(g["connectors"].values()))
        addr_key = _address_key(first.get("street"), first.get("postal_code"), first.get("city"))
        if addr_key is None:
            merged[location_id] = g
            continue
        key = (addr_key, (first.get("operator") or "").strip().lower())
        by_key.setdefault(key, []).append(g)

    for key, group_list in by_key.items():
        if len(group_list) == 1:
            g = group_list[0]
            merged[g["location_id"]] = g
            continue
        synthetic_id = f"addr_{hashlib.md5('|'.join(key).encode()).hexdigest()[:12]}"
        combined_connectors: dict[str, dict] = {}
        for g in group_list:
            combined_connectors.update(g["connectors"])
        merged[synthetic_id] = {"location_id": synthetic_id, "connectors": combined_connectors, "is_synthetic": True}

    for location_id, g in merged.items():
        connectors = g["connectors"]
        first = next(iter(connectors.values()))
        g["station_name"] = first.get("station_name")
        g["street"] = first.get("street")
        g["city"] = first.get("city")
        g["postal_code"] = first.get("postal_code")
        g["operator"] = first.get("operator")
        g["latitude"] = first.get("latitude")
        g["longitude"] = first.get("longitude")
        g["distance_km"] = first.get("distance_km")
        g["open_24h"] = first.get("open_24h")
        g["opening_times"] = first.get("opening_times") or []
        g["count_total"] = len(connectors)
        g["count_available"] = sum(1 for c in connectors.values() if c.get("status") == "Available")
        g["price"] = next((c.get("price") for c in connectors.values() if c.get("price")), None)
        kwh = [c["price_kwh"] for c in connectors.values() if c.get("price_kwh") is not None]
        g["price_kwh"] = min(kwh) if kwh else None
        mins = [c["price_min"] for c in connectors.values() if c.get("price_min") is not None]
        maxs = [c["price_max"] for c in connectors.values() if c.get("price_max") is not None]
        g["price_min"] = min(mins) if mins else None
        g["price_max"] = max(maxs) if maxs else None
        g["price_currency"] = next((c.get("price_currency") for c in connectors.values() if c.get("price_currency")), None)
        g["price_provider"] = next((c.get("price_provider") for c in connectors.values() if c.get("price_provider")), None)
        g.setdefault("is_synthetic", False)
    return merged


def _address_key(street: str | None, postal_code: str | None, city: str | None) -> str | None:
    if not street or not postal_code or not city:
        return None

    def norm(value: str) -> str:
        return re.sub(r"[^a-z0-9]", "", value.lower())

    n_street, n_pc, n_city = norm(street), norm(str(postal_code)), norm(city)
    if not n_street or not n_pc or not n_city:
        return None
    return f"{n_street}|{n_pc}|{n_city}"


def _parse_hhmm(value) -> int | None:
    """'HH:MM' -> minutes since midnight, None if unparseable."""
    try:
        hours, minutes = str(value).split(":")
        return int(hours) * 60 + int(minutes)
    except (ValueError, AttributeError):
        return None


def is_open_now(opening_times: list | None, now: datetime | None = None) -> bool | None:
    """Evaluate the structured OpeningTimes schedule.

    Format (legacy WFS shape, kept as the internal normal form — see
    ocpi.opening_times_from_ocpi):
    [{"on": "Saturday", "Period": [{"begin": "07:30", "end": "20:00"}]}, ...]

    Stations are all in Switzerland, so the schedule is evaluated in
    Europe/Zurich regardless of the HA instance's timezone. Returns None
    when no schedule data is present (24h sites leave OpeningTimes empty) —
    callers must treat that as "unknown", not "closed". A weekday absent
    from a non-empty schedule counts as closed on that day."""
    if not opening_times:
        return None
    try:
        now = now or datetime.now(ZoneInfo("Europe/Zurich"))
        weekday = now.strftime("%A")
        minutes = now.hour * 60 + now.minute
        for entry in opening_times:
            if not isinstance(entry, dict) or entry.get("on") != weekday:
                continue
            for period in _as_list(entry.get("Period")):
                if not isinstance(period, dict):
                    continue
                begin = _parse_hhmm(period.get("begin"))
                end = _parse_hhmm(period.get("end"))
                if begin is None or end is None:
                    continue
                if begin <= end:
                    if begin <= minutes < end:
                        return True
                # Overnight period (e.g. 22:00-06:00) wraps past midnight
                elif minutes >= begin or minutes < end:
                    return True
        return False
    except Exception:  # noqa: BLE001 - malformed schedule data must never break a refresh
        return None


API_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def weekly_opening_periods(opening_times: list | None) -> dict[int, list[str]] | None:
    """The schedule as weekday index (0 = Monday) -> sorted display periods
    ('07:30–20:00'). Days the schedule omits are absent (closed all day).
    Returns None when there is no usable schedule data at all (e.g. 24h
    sites leave OpeningTimes empty)."""
    if not opening_times:
        return None
    try:
        week: dict[int, list[str]] = {}
        for entry in opening_times:
            if not isinstance(entry, dict) or entry.get("on") not in API_WEEKDAYS:
                continue
            index = API_WEEKDAYS.index(entry["on"])
            for period in _as_list(entry.get("Period")):
                if isinstance(period, dict) and period.get("begin") and period.get("end"):
                    week.setdefault(index, []).append(f"{period['begin']}–{period['end']}")
        for periods in week.values():
            periods.sort()
        return week or None
    except Exception:  # noqa: BLE001 - malformed schedule data must never break a refresh
        return None


def is_closed_all_day_today(location: dict, now: datetime | None = None) -> bool:
    """True when the schedule marks today as fully closed (no opening
    periods at all, e.g. Sundays at supermarket sites) — lets UIs say
    "closed today" instead of just "closed" (which also covers being
    outside today's hours)."""
    if location.get("open_24h"):
        return False
    week = weekly_opening_periods(location.get("opening_times"))
    if not week:
        return False
    now = now or datetime.now(ZoneInfo("Europe/Zurich"))
    return not week.get(now.weekday())


def site_status(location: dict) -> str:
    """Derived overall status of a whole site. Returns one of:
    available / occupied / closed / out_of_service / unknown.

    Closed is detected two ways: (1) the structured OpeningTimes schedule
    says the site is currently outside its opening hours — this wins even
    over Available connectors, since some operators keep reporting Available
    while the site is inaccessible (user report, 2026-07-19); (2) no
    schedule data, but every connector is OutOfService at a non-24h site —
    that pattern reliably means "closed right now" as opposed to a genuinely
    broken 24h site."""
    connectors = location.get("connectors", {})
    statuses = {c.get("status") for c in connectors.values()}
    if not location.get("open_24h") and is_open_now(location.get("opening_times")) is False:
        return "closed"
    if "Available" in statuses:
        return "available"
    if "Occupied" in statuses:
        return "occupied"
    if statuses and statuses <= {"OutOfService"}:
        return "out_of_service" if location.get("open_24h") else "closed"
    return "unknown"


def icon_for_status(status: str | None) -> str:
    if status == "Available":
        return "mdi:ev-station"
    if status == "Occupied":
        return "mdi:car-electric"
    if status == "OutOfService":
        return "mdi:alert-circle-outline"
    return "mdi:help-circle-outline"


def apply_filters(
    stations: dict[str, dict],
    min_power_kw: float,
    plug_type: str,
    status: str,
    operator: str,
) -> dict[str, dict]:
    """Filter stations using canonical (language-independent) filter values."""
    result = {}
    for station_id, s in stations.items():
        if s["power_kw"] < min_power_kw:
            continue
        if plug_type != FILTER_ALL and plug_type not in s["plugs"]:
            continue
        if status == STATUS_AVAILABLE and s["status"] != "Available":
            continue
        if status == STATUS_OCCUPIED and s["status"] != "Occupied":
            continue
        if operator != FILTER_ALL and s["operator"] != operator:
            continue
        result[station_id] = s
    return result


async def async_fetch_stations(hass: HomeAssistant, lat: float, lon: float, radius_km: float) -> dict[str, dict]:
    """All charge points within radius_km of (lat, lon), keyed by EvseID.
    Served from the shared OCPI store (refreshed at most once per poll
    cycle; see OcpiStore)."""
    store = _get_store(hass)
    await store.async_refresh()
    return store.stations_in_radius(lat, lon, radius_km)


async def async_fetch_station_by_id(hass: HomeAssistant, evse_id: str) -> dict | None:
    """Fetch a single station's current data by its EvseID — the stable,
    human/QR-code-facing identifier printed on the charger itself. Served
    from the shared store; the store falls back to a Locations delta when
    a status record references an unknown location."""
    store = _get_store(hass)
    await store.async_refresh()
    return store.get_station(evse_id)


async def async_fetch_stations_by_evse_ids(hass: HomeAssistant, evse_ids: list[str]) -> dict[str, dict]:
    """Fetch specific connectors by their EvseIDs. Used to refresh a
    location favorite whose group was formed via the address fallback in
    group_by_location, where no single ChargingStationId covers the whole
    site. Returns a dict keyed by evse_id, empty if none of them exist
    anymore."""
    store = _get_store(hass)
    await store.async_refresh()
    out: dict[str, dict] = {}
    for evse_id in evse_ids:
        station = store.get_station(evse_id)
        if station is None:
            continue
        if _keeps_existing(out.get(station["evse_id"]), station):
            continue
        out[station["evse_id"]] = dict(station)
    return out


async def async_fetch_station_location(hass: HomeAssistant, charging_station_id: str) -> dict[str, dict]:
    """Fetch every charge point (EVSE) at one physical site, keyed by
    evse_id. ChargingStationId is "COUNTRY/PARTY/LocationID" in the OCPI
    era — resolved via the Locations single-object endpoint. Legacy WFS-era
    ids (no slashes) are resolved best-effort against the store; anything
    that can't be matched yields an empty dict."""
    session = async_get_clientsession(hass)
    if charging_station_id.startswith(FEDERAL_ID_PREFIX):
        # Federal GeoJSON site: one feature covers the whole site — its
        # popup carries one connector table per charge point and enumerates
        # the site's EvseIDs in the same order. Rebuild per-connector
        # station dicts from that pair; grouped under the pinned id so
        # group_by_location() hands the caller's group back.
        store = _get_store(hass)
        await store.async_refresh()
        lid = charging_station_id[len(FEDERAL_ID_PREFIX):]
        feature = store.federal_features_by_lid.get(lid)
        if feature is None:
            return {}
        site = parse_federal_feature(feature)
        if site is None:
            return {}
        evse_ids = federal_evse_ids(feature)
        connectors: dict[str, dict] = {}
        if len(evse_ids) == len(site["connectors"]):
            rows = list(zip(evse_ids, site["connectors"]))
        else:
            # counts disagree (the site changed between syncs) — degrade to
            # one aggregate connector so the favorite still tracks the site
            rows = [(
                lid,
                {
                    "status": site["status"],
                    "plug": (site["plugs"] or [None])[0],
                    "power_kw": site["power_kw"],
                },
            )]
        for evse_id, conn in rows:
            connectors[evse_id] = {
                "id": evse_id,
                "evse_id": evse_id,
                "charging_station_id": charging_station_id,
                "latitude": site["latitude"],
                "longitude": site["longitude"],
                "distance_km": None,
                "status": conn["status"],
                "power_kw": conn["power_kw"],
                "plugs": [conn["plug"]] if conn["plug"] else [],
                "operator": None,
                "station_name": None,
                "street": None,
                "city": None,
                "postal_code": None,
                "last_update": None,
                "open_24h": None,
                "opening_times": [],
                "payment_options": [],
                "renewable_energy": None,
                "accessibility": [],
                "price": None,
                "price_kwh": None,
                "price_currency": None,
                "price_provider": None,
            }
        return connectors
    parts = charging_station_id.split("/")
    if len(parts) == 3 and len(parts[0]) == 2:
        try:
            loc = await fetch_single_location(session, parts[0], parts[1], parts[2])
        except Exception:
            loc = None
        if loc:
            stations = parse_location(loc)
            return {s["evse_id"]: s for s in stations if s.get("evse_id")}
        return {}
    # Legacy WFS-era id: exact EvseID echo or address-merged group pins
    store = _get_store(hass)
    await store.async_refresh()
    direct = store.get_station(charging_station_id)
    if direct is None:
        return {}
    site = await async_resolve_site(hass, direct)
    if site is None:
        return {direct["evse_id"]: dict(direct)}
    return {eid: dict(c) for eid, c in site["connectors"].items()}


SITE_RESOLVE_RADIUS_KM = 0.3


async def async_resolve_site(hass: HomeAssistant, station: dict) -> dict | None:
    """Expand one resolved connector to its full physical site.

    A direct EvseID or ChargingStationId lookup can under-count a site:
    several operators give each pole (Migros: CH*MIG*P*1797 vs *1813) or even
    each connector (aggregators, where ChargingStationId == EvseID) its own
    id, so only the operator+address merge in group_by_location sees the
    whole site. Fetch everything within a small radius around the connector's
    coordinates, group it, and return the merged group containing the
    connector — or None if it can't be resolved (caller falls back to the
    ungrouped result)."""
    lat, lon = station.get("latitude"), station.get("longitude")
    evse_id = station.get("evse_id")
    if lat is None or lon is None or not evse_id:
        return None
    store = _get_store(hass)
    await store.async_refresh()
    nearby = store.stations_in_radius(lat, lon, SITE_RESOLVE_RADIUS_KM)
    for group in group_by_location(nearby).values():
        if evse_id in group["connectors"]:
            return group
    return None


class IchTankeStromCoordinator(DataUpdateCoordinator[dict]):
    """Fetches charging stations within the configured radius and applies the
    current (live-adjustable) filters from the config entry's options."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=UPDATE_INTERVAL_MINUTES),
        )
        self._entry = entry
        self._store = _get_store(hass)

    async def _async_update_data(self) -> dict:
        data = self._entry.data
        try:
            all_stations = await async_fetch_stations(
                self.hass,
                data[CONF_LATITUDE],
                data[CONF_LONGITUDE],
                data[CONF_RADIUS_KM],
            )
        except Exception as err:
            raise UpdateFailed(f"recharge-my-car.ch OCPI API unreachable: {err}") from err

        price_cache = get_price_cache(self.hass)
        await price_cache.async_ensure_fresh(self.hass)
        annotate_prices(price_cache, all_stations)

        # Optional Chargeprice layer (needs an API key; a silent no-op
        # otherwise). Best-effort — a price failure must never break a
        # status refresh.
        entry_opts = self._entry.options
        cp_cache = get_chargeprice_cache(self.hass)
        await cp_cache.async_annotate(
            self.hass,
            all_stations,
            data[CONF_LATITUDE],
            data[CONF_LONGITUDE],
            data[CONF_RADIUS_KM],
            entry_opts.get(CONF_CHARGEPRICE_API_KEY, self._entry.data.get(CONF_CHARGEPRICE_API_KEY)),
            entry_opts.get(CONF_CHARGEPRICE_CURRENCY, self._entry.data.get(CONF_CHARGEPRICE_CURRENCY, DEFAULT_CHARGEPRICE_CURRENCY)),
            entry_opts.get(CONF_PRICE_MATCH_RADIUS_M, self._entry.data.get(CONF_PRICE_MATCH_RADIUS_M, DEFAULT_PRICE_MATCH_RADIUS_M)),
        )

        options = self._entry.options
        filtered = apply_filters(
            all_stations,
            options.get(CONF_MIN_POWER_KW, DEFAULT_MIN_POWER_KW),
            options.get(CONF_PLUG_TYPE, FILTER_ALL),
            options.get(CONF_STATUS, FILTER_ALL),
            options.get(CONF_OPERATOR, FILTER_ALL),
        )

        plug_types = sorted({p for s in all_stations.values() for p in s["plugs"]})
        operators = sorted({s["operator"] for s in all_stations.values() if s["operator"]})

        # Available count per plug type. Respects the min-power and operator
        # filters but deliberately ignores the plug-type and status filters —
        # those only shape the map view, and a "free CCS" sensor must not
        # drop to 0 just because the map is currently filtered to Type 2.
        # A station listing several plug types counts once per type.
        base = apply_filters(
            all_stations,
            options.get(CONF_MIN_POWER_KW, DEFAULT_MIN_POWER_KW),
            FILTER_ALL,
            FILTER_ALL,
            options.get(CONF_OPERATOR, FILTER_ALL),
        )
        available_by_plug_type = {p: 0 for p in KNOWN_PLUG_TYPES}
        for s in base.values():
            if s["status"] != "Available":
                continue
            for p in s["plugs"]:
                available_by_plug_type[p] = available_by_plug_type.get(p, 0) + 1

        return {
            "all_stations": all_stations,
            "filtered_stations": filtered,
            # One entry per physical site (connectors that pass the filters,
            # grouped) — the map shows these instead of per-connector markers.
            "filtered_locations": group_by_location(filtered),
            "plug_types": plug_types,
            "operators": operators,
            "available_by_plug_type": available_by_plug_type,
            "count_total": len(all_stations),
            "count_filtered": len(filtered),
            "count_available_filtered": sum(
                1 for s in filtered.values() if s["status"] == "Available"
            ),
        }


class FavoriteStationCoordinator(DataUpdateCoordinator[dict]):
    """Fetches a single pinned favorite station's current status by its
    EvseID — independent of any location or radius."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=UPDATE_INTERVAL_MINUTES),
        )
        self._entry = entry

    async def _async_update_data(self) -> dict:
        evse_id = self._entry.data[CONF_STATION_ID]
        try:
            station = await async_fetch_station_by_id(self.hass, evse_id)
        except Exception as err:
            raise UpdateFailed(f"recharge-my-car.ch OCPI API unreachable: {err}") from err
        if station is None:
            raise UpdateFailed(f"Station {evse_id} no longer found in recharge-my-car.ch data")
        station = dict(station)
        price_cache = get_price_cache(self.hass)
        await price_cache.async_ensure_fresh(self.hass)
        station["price"] = price_cache.lookup(station.get("evse_id"), station.get("charging_station_id"))
        return station


class FavoriteLocationCoordinator(DataUpdateCoordinator[dict]):
    """Fetches every charge point at a single pinned physical site by its
    ChargingStationId — independent of any search location or radius."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=UPDATE_INTERVAL_MINUTES),
        )
        self._entry = entry

    async def _async_update_data(self) -> dict:
        location_id = self._entry.data[CONF_STATION_LOCATION_ID]
        evse_ids = self._entry.data.get(CONF_STATION_LOCATION_EVSE_IDS)
        try:
            if evse_ids:
                # Synthetic (address-merged) location — no single ChargingStationId
                # covers the whole site, so refetch by the pinned EvseIDs instead.
                connectors = await async_fetch_stations_by_evse_ids(self.hass, evse_ids)
            else:
                connectors = await async_fetch_station_location(self.hass, location_id)
        except Exception as err:
            raise UpdateFailed(f"recharge-my-car.ch OCPI API unreachable: {err}") from err
        if not connectors:
            if str(location_id).startswith(FEDERAL_ID_PREFIX):
                raise UpdateFailed(
                    f"Location {location_id} no longer exists in the federal GeoJSON supplement"
                )
            if "/" not in str(location_id):
                raise UpdateFailed(
                    f"Location {location_id} references the retired WFS data era "
                    "(pre v1.1.0). Delete and re-pin this favorite once."
                )
            raise UpdateFailed(f"Location {location_id} no longer has any connectors in recharge-my-car.ch data")

        price_cache = get_price_cache(self.hass)
        await price_cache.async_ensure_fresh(self.hass)
        annotate_prices(price_cache, connectors)

        groups = group_by_location(connectors)
        if evse_ids:
            return max(groups.values(), key=lambda g: len(g["connectors"]))
        return groups.get(location_id) or max(groups.values(), key=lambda g: len(g["connectors"]))
