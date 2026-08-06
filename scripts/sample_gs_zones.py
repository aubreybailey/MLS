#!/usr/bin/env python3
"""
Batch-sample GreatSchools zone assignments for a school district.

Generates a grid of lat/lon points within a district's bounding box and
queries GreatSchools' search page for the assigned school at each point.
GreatSchools embeds a gon.search JSON blob in the page HTML with an
"assigned": true flag on the zoned school — no browser rendering needed.

Results are stored as zone_samples via db.put_zone_sample().

Usage:
    python scripts/sample_gs_zones.py --leaid 2511130                  # Springfield
    python scripts/sample_gs_zones.py --leaid 2511130 --spacing 0.005  # denser grid
    python scripts/sample_gs_zones.py --leaid 2511130 --dry-run        # preview grid
"""

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db
from school_match import best_match, match_by_distinctive_token

GS_URL = ('https://www.greatschools.org/search/search.page'
          '?lat={lat}&lon={lon}'
          '&locationType=street_address&locationLabel={label}'
          '&gradeLevels=e&sort=distance')

HEADERS = {
    'User-Agent': ('Mozilla/5.0 (X11; Linux x86_64) '
                   'AppleWebKit/537.36 (KHTML, like Gecko) '
                   'Chrome/120.0.0.0 Safari/537.36'),
    'Accept': 'text/html,application/xhtml+xml',
    'Accept-Language': 'en-US,en;q=0.9',
}

GON_RE = re.compile(r'gon\.search=(\{.*?\});gon\.')


def _get_assigned(lat, lon, label, session):
    """Query GreatSchools for the assigned school at (lat, lon).
    Returns (school_name, district_name) or (None, None)."""
    url = GS_URL.format(lat=lat, lon=lon, label=label)
    try:
        r = session.get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return None, None
    except Exception:
        return None, None

    m = GON_RE.search(r.text)
    if not m:
        return None, None

    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None, None

    for s in data.get('schools', []):
        if s.get('assigned') is True:
            return s.get('name', ''), s.get('districtName', '')
    return None, None


def _match_ncessch(school_name, lat, lon, leaid=None):
    """Match a GreatSchools school name to an NCES id.
    When leaid is given, only consider schools in that district."""
    for level in ('elementary', 'other'):
        for radius in (4.0, 8.0):
            cands = db.schools_near(lat, lon, radius, level, 100)
            if leaid:
                cands = [c for c in cands if c.get('leaid') == leaid]
            hit = (best_match(school_name, cands)
                   or match_by_distinctive_token(school_name, cands))
            if hit:
                return hit['ncessch']
    return None


def _grid_points(lat_min, lat_max, lon_min, lon_max, spacing):
    """Generate a grid of (lat, lon) points within a bounding box."""
    points = []
    lat = lat_min
    while lat <= lat_max:
        lon = lon_min
        while lon <= lon_max:
            points.append((round(lat, 5), round(lon, 5)))
            lon += spacing
        lat += spacing
    return points


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--leaid', required=True,
                    help='NCES district id (e.g. 2511130 for Springfield)')
    ap.add_argument('--spacing', type=float, default=0.007,
                    help='grid spacing in degrees (~0.007 = 0.5mi)')
    ap.add_argument('--delay', type=float, default=0.4,
                    help='seconds between requests')
    ap.add_argument('--state', default='MA')
    ap.add_argument('--dry-run', action='store_true',
                    help='show grid points without querying')
    args = ap.parse_args()

    conn = sqlite3.connect(db.DB_PATH)

    # Get district school locations for bounding box
    schools = conn.execute(
        'SELECT name, lat, lon FROM schools '
        'WHERE leaid = ? AND lat IS NOT NULL',
        (args.leaid,)).fetchall()
    if not schools:
        print(f'No schools found for leaid {args.leaid}')
        return 1

    # Use the most common city among schools as the label
    city_row = conn.execute(
        'SELECT city, COUNT(*) as cnt FROM schools '
        'WHERE leaid = ? AND city IS NOT NULL '
        'GROUP BY city ORDER BY cnt DESC LIMIT 1',
        (args.leaid,)).fetchone()
    label = city_row[0] if city_row else 'City'

    lats = [s[1] for s in schools]
    lons = [s[2] for s in schools]
    pad = args.spacing
    lat_min, lat_max = min(lats) - pad, max(lats) + pad
    lon_min, lon_max = min(lons) - pad, max(lons) + pad

    points = _grid_points(lat_min, lat_max, lon_min, lon_max, args.spacing)
    print(f'District: {label} (leaid {args.leaid})')
    print(f'Bbox: lat [{lat_min:.4f}, {lat_max:.4f}] '
          f'lon [{lon_min:.4f}, {lon_max:.4f}]')
    print(f'Grid: {len(points)} points at {args.spacing}° spacing')

    # Check which points already have samples
    existing = set()
    for lat, lon in points:
        row = conn.execute(
            'SELECT 1 FROM zone_samples '
            'WHERE abs(lat - ?) < 0.001 AND abs(lon - ?) < 0.001 '
            'AND level = "elementary"',
            (lat, lon)).fetchone()
        if row:
            existing.add((lat, lon))
    todo = [(lat, lon) for lat, lon in points if (lat, lon) not in existing]
    print(f'Already sampled: {len(existing)}, remaining: {len(todo)}')

    if args.dry_run:
        print(f'\nDry run: would query {len(todo)} points')
        for lat, lon in todo[:10]:
            print(f'  ({lat}, {lon})')
        if len(todo) > 10:
            print(f'  ... and {len(todo) - 10} more')
        return 0

    # Build the set of acceptable GS district names for this leaid.
    # GreatSchools returns names like "Springfield School District";
    # we accept any name that contains the city name.
    gs_district_name = None  # auto-detected on first hit

    import requests as req
    session = req.Session()

    assigned_count = 0
    matched_count = 0
    skipped_other_district = 0
    errors = 0
    school_hits = {}

    for i, (lat, lon) in enumerate(todo):
        name, district = _get_assigned(lat, lon, label, session)
        if name:
            # Skip points outside our target district
            in_district = False
            if district:
                if not gs_district_name:
                    # Auto-detect on first hit that contains our city
                    if label.lower() in district.lower():
                        gs_district_name = district
                        print(f'  Auto-detected GS district: '
                              f'{gs_district_name}')
                        in_district = True
                else:
                    in_district = (district == gs_district_name)
            else:
                in_district = True  # no district info = accept

            if not in_district:
                skipped_other_district += 1
                status = f'skip: {district}'
            else:
                assigned_count += 1
                nc = _match_ncessch(name, lat, lon, args.leaid)
                if nc:
                    matched_count += 1
                db.put_zone_sample(lat, lon, nc, name, district or '',
                                   args.state, source='greatschools-assigned')
                school_hits[name] = school_hits.get(name, 0) + 1
                tag = f'-> {nc}' if nc else '(no NCES match)'
                status = f'{name} {tag}'
        else:
            errors += 1
            status = 'no assignment'

        if (i + 1) % 10 == 0 or i == len(todo) - 1:
            print(f'  [{i+1}/{len(todo)}] ({lat},{lon}): {status}')

        time.sleep(args.delay)

    print(f'\nDone: {assigned_count}/{len(todo)} points got assignments, '
          f'{matched_count} matched NCES, '
          f'{skipped_other_district} outside district, {errors} errors')
    print(f'Unique schools seen: {len(school_hits)}')
    for name, cnt in sorted(school_hits.items(), key=lambda x: -x[1]):
        print(f'  {cnt:3d}  {name}')

    conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
