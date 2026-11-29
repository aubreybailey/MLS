#!/usr/bin/env python3
"""
Data-access facade: every read the app performs goes through this module.

The rest of the codebase divides cleanly around it:
  - api.py (this file): db tables, GPKG district/zone lookups,
    Nominatim/Overpass, and homeharvest listings -- all reachable as plain
    function calls with scalar/dict arguments and JSON-serializable returns.
  - search.py: quota-fill orchestration, DataFrame assembly, CLI, map.
  - web.py / notify.py: thin filtering/joining over what the API returns.

No pandas or streamlit types appear in any signature (pandas is used
internally only to keep NaN semantics identical to the pre-facade code).
That constraint is deliberate: an MCP server can wrap these functions
directly, exposing get_schools / resolve_school / get_districts as tools
without an adapter layer.
"""

import os
import sys
import json
import math
import time
import threading
import urllib.parse
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, 'scripts')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pandas as pd

import db
from school_district_lookup import lookup_coords, lookup_attendance_zone
from school_match import names_match
from homeharvest import scrape_property


# ---------------------------------------------------------------------------
# Geometry

def haversine_miles(lat1, lon1, lat2, lon2):
    """Great-circle distance in miles between two lat/lon points."""
    R = 3958.8
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# External-service plumbing (Nominatim / Overpass)

# Nominatim's usage policy caps clients at ~1 request/second and requires an
# identifying User-Agent. This lock + timestamp enforces that spacing across
# threads so parallel workers can't stampede the public server.
_NOMINATIM_UA = 'school-rental-search/1.0 (github.com/MLS rental+school finder)'
_OVERPASS_UA = _NOMINATIM_UA
_nominatim_lock = threading.Lock()
_nominatim_last = [0.0]
_NOMINATIM_MIN_INTERVAL = 1.1  # seconds between Nominatim calls

_OVERPASS_ENDPOINT = "https://overpass-api.de/api/interpreter"


def _http_get_json(url: str, timeout: float, user_agent: str):
    """GET a URL and parse JSON, with a hard timeout. Returns None on any failure."""
    try:
        req = urllib.request.Request(url, headers={'User-Agent': user_agent})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _nominatim_get(url: str, timeout: float = 8.0):
    """Rate-limited Nominatim GET (>=1.1s between calls, process-wide)."""
    with _nominatim_lock:
        wait = _NOMINATIM_MIN_INTERVAL - (time.monotonic() - _nominatim_last[0])
        if wait > 0:
            time.sleep(wait)
        result = _http_get_json(url, timeout, _NOMINATIM_UA)
        _nominatim_last[0] = time.monotonic()
    return result


def _nominatim_lookup(query_str: str) -> dict:
    url = (f"https://nominatim.openstreetmap.org/search"
           f"?q={urllib.parse.quote(query_str)}&format=json&limit=1&addressdetails=1")
    data = _nominatim_get(url, timeout=8.0)
    return data[0] if data else {}


def geocode(location: str) -> dict:
    """Resolve a place name to coordinates + state.

    Returns {'lat': float|None, 'lon': float|None, 'state': str|None}."""
    url = (f"https://nominatim.openstreetmap.org/search"
           f"?q={urllib.parse.quote(location)}&format=json&limit=1&addressdetails=1")
    data = _nominatim_get(url, timeout=8.0)
    if data:
        addr = data[0].get('address', {})
        state = addr.get('ISO3166-2-lvl4', '').replace('US-', '') or ''
        return {'lat': float(data[0]['lat']), 'lon': float(data[0]['lon']),
                'state': state}
    return {'lat': None, 'lon': None, 'state': None}


# Circuit breaker: the public Overpass server regularly goes unresponsive for
# hours (every query times out). Without this, a radius search resolving N
# uncached town zips would burn N x 12s in sequence before falling back.
_OVERPASS_COOLDOWN_S = 600
_overpass_down_until = [0.0]


def _overpass_zip_near(lat: float, lon: float, radius_m: int = 2000) -> str:
    """Find the most common addr:postcode on nodes near a point."""
    if time.monotonic() < _overpass_down_until[0]:
        return ''
    query = (f'[out:json][timeout:10];'
             f'node["addr:postcode"](around:{radius_m},{lat},{lon});'
             f'out tags;')
    url = f"{_OVERPASS_ENDPOINT}?data={urllib.parse.quote(query)}"
    result = _http_get_json(url, timeout=12.0, user_agent=_OVERPASS_UA)
    if result is None:
        _overpass_down_until[0] = time.monotonic() + _OVERPASS_COOLDOWN_S
        return ''
    if not result:
        return ''
    codes = [e['tags']['addr:postcode'] for e in result.get('elements', [])
             if 'addr:postcode' in e.get('tags', {})]
    return max(set(codes), key=codes.count) if codes else ''


def town_zip(name: str, lat: float, lon: float, state: str) -> str:
    """Resolve one town to a zip: Overpass postcode nodes first (parallel-safe),
    Nominatim only as a rate-limited fallback. Cached forever-ish (db)."""
    key = f'{name}|{state}'
    cached = db.get('town_zip', key)
    if cached:
        return cached

    code = _overpass_zip_near(lat, lon)
    if not code:
        nom = _nominatim_lookup(f"{name}, {state}")
        code = nom.get('address', {}).get('postcode', '')
    if code:                       # don't cache a failed lookup
        db.put('town_zip', key, code)
    return code


_CITIES_CSV = os.path.join(_HERE, 'us_cities.csv')
_cities = []                       # [(name, state, lat, lon)], loaded once
_cities_lock = threading.Lock()


def _load_cities() -> list:
    with _cities_lock:
        if not _cities:
            import csv
            with open(_CITIES_CSV, newline='') as f:
                for r in csv.DictReader(f):
                    try:
                        _cities.append((r['city'], r['state'],
                                        float(r['lat']), float(r['lon'])))
                    except (KeyError, ValueError):
                        continue
    return _cities


def towns_within(lat: float, lon: float, radius_miles: float,
                 verbose: bool = False) -> list:
    """All towns/cities within radius, nearest-first, as
    [{'name','state','lat','lon','distance_mi'}].

    Sourced from the bundled us_cities.csv (Census Gazetteer places + New
    England county subdivisions, so MA towns like Natick are present). This
    used to be a live Overpass query, but the public Overpass server goes
    unresponsive for long stretches and the search then silently collapsed
    to the primary city only. A local table can't fail that way.

    The town at the center itself (distance < 0.5 mi) is excluded: the caller
    already searches the primary location first."""
    towns = []
    for name, state, tlat, tlon in _load_cities():
        # cheap bounding-box reject before the trig
        if abs(tlat - lat) * 69.0 > radius_miles:
            continue
        d = haversine_miles(lat, lon, tlat, tlon)
        if 0.5 <= d <= radius_miles:
            towns.append({'name': name, 'state': state, 'lat': tlat,
                          'lon': tlon, 'distance_mi': d})
    towns.sort(key=lambda t: t['distance_mi'])
    if verbose and not towns:
        print("  No towns found within radius; searching primary city only.")
    return towns


# ---------------------------------------------------------------------------
# Listings

def get_listings(location: str, listing_type: str = 'for_rent',
                 past_days: int = 30) -> list:
    """Raw listings for a location as a list of dicts (one per listing).

    Thin wrapper over homeharvest. NaN values are preserved as-is (callers use
    pd.notna, and notify's dedup keys depend on the exact string forms), and
    scrape exceptions propagate so the caller can report a skipped location."""
    raw = scrape_property(location=location, listing_type=listing_type,
                          past_days=past_days)
    if raw is None or raw.empty:
        return []
    return raw.to_dict('records')


# ---------------------------------------------------------------------------
# Schools / districts / zones

def get_schools(lat: float, lon: float, radius_miles: float = 5.0,
                level: str = None, limit: int = 100) -> list:
    """Schools near a point, nearest first, each joined with its rating.

    Rows carry the NCES directory fields plus 'distance_mi', 'rating' and
    'rating_source' (rating None when absent or stale; source='manual' rows
    never expire). The join lives here so callers only filter and display."""
    return db.schools_near(lat, lon, radius_miles, level, limit)


def get_school(ncessch: str):
    """One school (directory + rating) by NCES id, or None."""
    return db.get_school(ncessch)


def get_districts(lat: float, lon: float) -> dict:
    """School district(s) serving a point.

    Returns {'unified': {...}} XOR {'elementary': {...}[, 'secondary': {...}]}
    plus 'error' (None on success). Each district dict has name/geoid/
    low_grade/high_grade; geoid equals the NCES leaid, so it joins directly to
    the schools table."""
    dr = lookup_coords(float(lat), float(lon))
    out = {'error': dr.get('error')}
    for label, info in (dr.get('school_districts') or {}).items():
        out[label] = {
            'name': info.get('name', ''),
            'geoid': info.get('geoid', ''),
            'low_grade': info.get('low_grade', ''),
            'high_grade': info.get('high_grade', ''),
        }
    return out


def get_attendance_zone(lat: float, lon: float, state: str = None) -> dict:
    """Which schools' attendance zones contain this point?

    {'status': 'assigned'|'unzoned'|'unavailable', 'zones': {level: {...}}}.
    Never guesses: 'unzoned' means the district did not participate in SABS,
    and nearest-school substitution is wrong 43.6% of the time."""
    return lookup_attendance_zone(float(lat), float(lon), state)


# ---------------------------------------------------------------------------
# Ratings (area cells + per-address resolution)

class Session:
    """Per-search in-memory memo for area-ratings cells, shared across
    enrichment worker threads. Create one per search run; None means one-off
    (the db-backed cache still applies)."""

    def __init__(self):
        self.ratings_memo = {}
        self.lock = threading.Lock()


def new_session() -> Session:
    return Session()


AREA_RADIUS_MILES = 3.0


def get_area_ratings(lat: float, lon: float, session: Session = None) -> dict:
    """Ratings of the schools within AREA_RADIUS_MILES of the ~1km cell
    containing a point, from the local school database only.

    No live lookups: ratings come from the school_ratings table that
    scripts/setup_state.py builds (state test scores in the free build, plus
    GreatSchools with --non-free). The cell CENTROID is used, not the raw
    coords, so every address in a cell gets the same answer.

    Returns {level: {'rating','count','top_school','top_rating','schools':[...]}}
    for elementary/middle/high/other; 'rating' is the plain average and None
    when no rated school is in range."""
    cell_lat, cell_lon = round(float(lat), 2), round(float(lon), 2)
    cache_key = f'{cell_lat},{cell_lon}'
    if session is not None:
        with session.lock:
            if cache_key in session.ratings_memo:
                return session.ratings_memo[cache_key]

    near = db.schools_near(cell_lat, cell_lon, AREA_RADIUS_MILES, limit=1000)
    r = {}
    for level in ('elementary', 'middle', 'high', 'other'):
        rated = [s for s in near
                 if s.get('level') == level and s.get('rating') is not None]
        if rated:
            top = max(rated, key=lambda s: s['rating'])
            r[level] = {
                'rating': round(sum(s['rating'] for s in rated) / len(rated), 1),
                'count': len(rated),
                'top_school': top['name'],
                'top_rating': top['rating'],
                'schools': [{'name': s['name'], 'rating': s['rating'],
                             'ncessch': s['ncessch']} for s in rated],
            }
        else:
            r[level] = {'rating': None, 'count': 0, 'top_school': None,
                        'top_rating': None, 'schools': []}
    if session is not None:
        with session.lock:
            session.ratings_memo[cache_key] = r
    return r


# SABS encodes attendance-zone level as 1/2/3; our vocabulary is by name.
_SABS_LEVEL = {'elementary': ('1', 'primary'), 'middle': ('2', 'middle'),
               'high': ('3', 'high')}


def _rating_for_school(name: str, ncessch: str, ratings: dict):
    """Rating for one specific school.

    Prefers the school_ratings row (exact, keyed by NCES id) and falls back to
    name-matching against the rated schools near this cell (same local
    database, for zones whose NCES id didn't join). Returns None when the school can't be
    identified confidently -- the caller then keeps the area average and marks
    it unconfirmed rather than attaching another school's number."""
    if ncessch:
        stored = db.get_school_rating(ncessch)
        if stored is not None:
            return stored
    if not name:
        return None
    for level in ('elementary', 'middle', 'high', 'other'):
        for s in (ratings.get(level) or {}).get('schools', []) or []:
            if s.get('rating') is not None and names_match(name, s.get('name', '')):
                return s['rating']
    return None


def _resolve_level(level: str, zones: dict, leaid: str, ratings: dict,
                   area_avg, lat: float = None, lon: float = None):
    """Best available rating for one school level at one address.

    Returns (rating, best_case, school_name, source, unrated_count).

    Same precedence at every level, so a filter means the same thing whichever
    one the user picks:
      zoned          the address's assigned school (SABS), exactly
      zoned-inferred assigned school from a nearby sampled GreatSchools point,
                     for districts SABS never covered (scripts/sample_zones)
      district-sole  the district has one school at this level, so no ambiguity
      district-min   worst school in the district -- a floor, not a guess
      area-avg       last resort ~3mi average; NOT a bound, since the radius
                     crosses district lines
    """
    school, source, best, unrated = '', 'area-avg', None, 0
    rating = area_avg

    keys = _SABS_LEVEL.get(level, ())
    zone = next((zones[k] for k in keys if k in zones), None) if zones else None
    if zone:
        school = zone.get('school', '')
        assigned = _rating_for_school(school, zone.get('ncessch', ''), ratings)
        if assigned is not None:
            return assigned, None, school, 'zoned', 0
        source = 'zoned-unrated'

    # A choice/lottery district (Boston, Acton-Boxborough) has no geographic
    # zone, so a nearby sample would pin the address to one arbitrary school.
    # Skip the sample tier there and report the floor as a genuine bound.
    zoning = db.get_district_zoning(leaid) if leaid else 'unknown'

    # No SABS zone: fall back to a nearby sampled assignment before the floor.
    if source != 'zoned-unrated' and zoning != 'choice' \
            and lat is not None and lon is not None:
        s = db.nearest_zone_sample(lat, lon, level=level)
        if s and s.get('ncessch') and s.get('confidence', 0) >= 0.8:
            r = db.get_school_rating(s['ncessch'])
            if r is not None:
                return r, None, s.get('school_name', ''), 'zoned-inferred', 0

    if leaid:
        cands = db.schools_in_district(leaid, level)
        rated = [c for c in cands if c.get('rating') is not None]
        if rated:
            worst = min(c['rating'] for c in rated)
            if len(cands) == 1:
                return worst, worst, cands[0]['name'], 'district-sole', 0
            # In a choice district every school is genuinely reachable from any
            # address, so the worst is a true floor -- label it as choice so the
            # note explains why, rather than implying an undiscovered zone.
            src = 'district-choice' if zoning == 'choice' else 'district-min'
            return (worst, max(c['rating'] for c in rated), school,
                    src, len(cands) - len(rated))
    return rating, best, school, source, unrated


def _source_note(source: str, worst, best, unrated: int) -> str:
    """User-facing caveat for a school rating. Empty when exact."""
    if source in ('zoned', 'district-sole'):
        return ''
    if source == 'district-min':
        rng = f"{worst}-{best}" if best is not None and best != worst else f"{worst}"
        note = f"not exact - worst case ({rng} across district)"
        if unrated:
            return note + f", {unrated} unrated"
        return note
    if source == 'district-choice':
        rng = f"{worst}-{best}" if best is not None and best != worst else f"{worst}"
        return f"school-choice district - any school possible; worst ({rng}) shown"
    if source == 'zoned-inferred':
        return 'assigned school (inferred from a nearby sampled point, not SABS)'
    if source == 'zoned-unrated':
        return 'school known, no rating available'
    return '*confirm elementary - area average only'


def resolve_school(lat: float, lon: float, level: str, zones: dict = None,
                   districts: dict = None, area: dict = None,
                   session: Session = None) -> dict:
    """Which school serves this address at this level, and how sure are we?

    Standalone entry point for one address (MCP-friendly). Fetches whichever
    of zones/districts/area the caller didn't supply, then applies the same
    precedence as listing enrichment. Note the enrichment path calls
    _resolve_level directly with its own already-fetched inputs; this wrapper
    exists for callers outside a search run.

    Returns {'level','rating','best_case','school','source','unrated','note'}.
    """
    if zones is None:
        z = get_attendance_zone(lat, lon)
        zones = z.get('zones') or {} if z.get('status') == 'assigned' else {}
    if districts is None:
        districts = get_districts(lat, lon)
    if area is None:
        area = get_area_ratings(lat, lon, session)

    elem_leaid = (districts.get('unified') or districts.get('elementary') or {}).get('geoid', '')
    if level == 'high':
        leaid = (districts.get('secondary') or {}).get('geoid', '') or elem_leaid
    else:
        leaid = elem_leaid

    area_avg = (area.get(level) or {}).get('rating')
    rating, best, school, source, unrated = _resolve_level(
        level, zones, leaid, area, area_avg, lat, lon)
    return {'level': level, 'rating': rating, 'best_case': best,
            'school': school, 'source': source, 'unrated': unrated,
            'note': _source_note(source, rating, best, unrated)}


# ---------------------------------------------------------------------------
# Listing enrichment

ROOM_KEYWORDS = ['rooming', 'room for rent', 'room rental', 'single room',
                 'not the entire', 'shared', 'room in', 'one room', '1 room']

DEFAULT_MORTGAGE_RATE = 0.068
DEFAULT_DOWN_PAYMENT = 0.20
MORTGAGE_TERM_MONTHS = 360  # 30 years


def monthly_cost(price: float, city: str, state: str,
                 rate: float = DEFAULT_MORTGAGE_RATE,
                 down_pct: float = DEFAULT_DOWN_PAYMENT,
                 hoa: float = 0) -> dict:
    """Estimate monthly ownership cost for a sale listing.

    Returns {mortgage, tax, hoa, total, tax_rate_per_1000, tax_source}."""
    loan = price * (1 - down_pct)
    monthly_rate = rate / 12
    if monthly_rate > 0 and loan > 0:
        mortgage = loan * monthly_rate / (1 - (1 + monthly_rate) ** -MORTGAGE_TERM_MONTHS)
    else:
        mortgage = 0

    tax_monthly = 0
    tax_rate = None
    tax_source = 'default'
    tr = db.get_tax_rate(state, city) if city and state else None
    if tr and tr['res_rate']:
        tax_rate = tr['res_rate']
        tax_monthly = price * tax_rate / 1000 / 12
        tax_source = f"FY{tr['fiscal_year']}"
    else:
        tax_rate = 12.0
        tax_monthly = price * tax_rate / 1000 / 12
        tax_source = 'est'

    return {
        'mortgage': round(mortgage),
        'tax': round(tax_monthly),
        'hoa': round(hoa),
        'total': round(mortgage + tax_monthly + hoa),
        'tax_rate_per_1000': tax_rate,
        'tax_source': tax_source,
    }


def enrich_listing(listing: dict, session: Session = None,
                   listing_type: str = 'for_rent',
                   mortgage_rate: float = DEFAULT_MORTGAGE_RATE,
                   down_pct: float = DEFAULT_DOWN_PAYMENT) -> dict:
    """Enrich one raw listing (dict) with warning flags and school data.

    Thread-safe: only the shared session memo is mutated, and only under its
    lock. lookup_coords is lru_cache'd (already thread-safe)."""
    row = listing
    lat, lon = row.get('latitude'), row.get('longitude')
    sqft, price = row.get('sqft'), row.get('list_price')
    days_on_mls = row.get('days_on_mls')
    text = str(row.get('text', '')).lower() if pd.notna(row.get('text')) else ''

    # Build warning flags
    flags = []
    if pd.notna(row.get('unit')) and row.get('unit'):
        flags.append('UNIT')
    if any(kw in text for kw in ROOM_KEYWORDS):
        flags.append('ROOM')
    if pd.notna(sqft) and sqft > 10000:
        flags.append('SQFT?')
    if pd.notna(sqft) and pd.notna(price) and sqft > 0 and price / sqft < 0.50:
        flags.append('PRICE?')
    if pd.notna(days_on_mls) and days_on_mls > 60:
        flags.append(f'OLD({int(days_on_mls)}d)')
    style = str(row.get('style', '')).upper() if pd.notna(row.get('style')) else ''
    if any(x in style for x in ['CONDO', 'DUPLEX', 'MULTI', 'TRIPLEX']):
        flags.append('MULTI')

    # Get school data
    district, district_grades = '', ''
    district_hs, district_hs_grades = '', ''
    elem_school, elem_source = '', 'area-avg'
    mid_school, mid_source = '', 'area-avg'
    high_school_name, high_source = '', 'area-avg'
    elem_best = mid_best = high_best = None
    elem_unrated = mid_unrated = high_unrated = 0
    elem_leaid, hs_leaid = '', ''
    elem, mid, high = None, None, None
    top_school, top_rating = '', None
    school_count = 0

    if pd.notna(lat) and pd.notna(lon):
        try:
            d = get_districts(float(lat), float(lon))
            if not d.get('error'):

                def _fmt(info):
                    return (info.get('name', ''),
                            f"{info.get('low_grade', '?')}-{info.get('high_grade', '?')}")

                # A point is served either by one unified district or by an
                # elementary + secondary pair -- never both (verified: zero
                # overlap across 166 sampled points in 26 states). Surface the
                # secondary district separately so the high-school district
                # isn't dropped, which it was for all 20 scsd states.
                if 'unified' in d:
                    district, district_grades = _fmt(d['unified'])
                    elem_leaid = d['unified'].get('geoid', '')
                else:
                    if 'elementary' in d:
                        district, district_grades = _fmt(d['elementary'])
                        elem_leaid = d['elementary'].get('geoid', '')
                    if 'secondary' in d:
                        district_hs, district_hs_grades = _fmt(d['secondary'])
                        hs_leaid = d['secondary'].get('geoid', '')
        except Exception:
            pass

        r = get_area_ratings(float(lat), float(lon), session)

        elem_data = r.get('elementary', {})
        mid_data = r.get('middle', {})
        high_data = r.get('high', {})

        elem = elem_data.get('rating')
        mid = mid_data.get('rating')
        high = high_data.get('rating')

        # Resolve every level the same way, so whichever level the user
        # filters on carries the same guarantee. See _resolve_level.
        try:
            z = get_attendance_zone(float(lat), float(lon), row.get('state'))
            zones = z.get('zones') or {} if z.get('status') == 'assigned' else {}

            elem, elem_best, elem_school, elem_source, elem_unrated = _resolve_level(
                'elementary', zones, elem_leaid, r, elem, float(lat), float(lon))
            mid, mid_best, mid_school, mid_source, mid_unrated = _resolve_level(
                'middle', zones, elem_leaid, r, mid)
            # High school often sits in a separate secondary district; fall back
            # to the unified district when there isn't one.
            high, high_best, high_school_name, high_source, high_unrated = _resolve_level(
                'high', zones, hs_leaid or elem_leaid, r, high)
        except Exception:
            pass

        # Get top school (highest rated across all levels)
        for level_data in [elem_data, mid_data, high_data]:
            if level_data.get('top_rating') and (top_rating is None or level_data['top_rating'] > top_rating):
                top_school = level_data.get('top_school', '')
                top_rating = level_data.get('top_rating')
            school_count += level_data.get('count', 0)

    city_name = row.get('city', '')
    state_code = row.get('state', '')

    result = {
        'address': row.get('full_street_line', row.get('street', '')),
        'city': city_name,
        'state': state_code,
        'zip': row.get('zip_code', ''),
        'price': int(price) if pd.notna(price) else None,
        'beds': int(row['beds']) if pd.notna(row.get('beds')) else None,
        'baths': int(row['full_baths']) if pd.notna(row.get('full_baths')) else None,
        'sqft': int(sqft) if pd.notna(sqft) else None,
        'lat': float(lat) if pd.notna(lat) else None,
        'lon': float(lon) if pd.notna(lon) else None,
        'url': row.get('property_url', ''),
        'flags': '|'.join(flags) if flags else '',
        'listing_type': listing_type,
        'district': district,
        'district_grades': district_grades,
        'district_hs': district_hs,
        'district_hs_grades': district_hs_grades,
        'elem': elem,
        'elem_school': elem_school,
        'elem_best': elem_best,
        'elem_source': elem_source,
        'elem_confirm': _source_note(elem_source, elem, elem_best, elem_unrated),
        'mid': mid,
        'mid_school': mid_school,
        'mid_best': mid_best,
        'mid_source': mid_source,
        'mid_confirm': _source_note(mid_source, mid, mid_best, mid_unrated),
        'high': high,
        'high_school': high_school_name,
        'high_best': high_best,
        'high_source': high_source,
        'high_confirm': _source_note(high_source, high, high_best, high_unrated),
        'top_school': top_school,
        'top_rating': top_rating,
        'school_count': school_count,
    }

    if listing_type == 'for_sale' and pd.notna(price):
        hoa = row.get('hoa_fee', 0)
        hoa = float(hoa) if pd.notna(hoa) else 0
        mc = monthly_cost(float(price), city_name, state_code,
                          rate=mortgage_rate, down_pct=down_pct, hoa=hoa)
        result.update({
            'monthly': mc['total'],
            'monthly_mortgage': mc['mortgage'],
            'monthly_tax': mc['tax'],
            'monthly_hoa': mc['hoa'],
            'tax_rate': mc['tax_rate_per_1000'],
            'tax_source': mc['tax_source'],
            'hoa_fee': round(hoa),
        })

    return result


# ---------------------------------------------------------------------------
# Misc

def get_stats() -> dict:
    """Cache/table statistics for the local store."""
    return db.stats()


def get_city_coverage(state: str = None, complete_only: bool = False) -> list:
    """City-sweep coverage rows: where our rating data is verifiably complete.

    Each row is {state, city, total_listed, seen, matched, complete, swept_at}.
    Sourced from the city_coverage table the sweep writes -- lets callers (and
    an MCP client) ask 'is this town's roster fully covered?' without re-running
    a scrape."""
    return db.city_coverage(state, complete_only)
