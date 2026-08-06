#!/usr/bin/env python3
"""
Scrape Springfield Public Schools' official boundary assignment system.

Queries every street + building number in the district's ASP.NET lookup tool
at web.springfieldpublicschools.com, extracting elementary/middle/high school
assignments. Each address is geocoded and stored as a zone_sample.

The boundary system lists ~2000 streets with ~20-40 addresses each. We sample
one address per street to get broad coverage quickly (~2000 queries), then
optionally fill in all addresses for dense boundary data.

Usage:
    python scripts/scrape_springfield_zones.py                    # one per street
    python scripts/scrape_springfield_zones.py --all-addresses    # every address
    python scripts/scrape_springfield_zones.py --dry-run          # preview only
"""

import argparse
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db
from school_match import best_match, match_by_distinctive_token

URL = ('https://web.springfieldpublicschools.com'
       '/SchoolAssignments/Boundary_Assignment.aspx')
HEADERS = {
    'User-Agent': ('Mozilla/5.0 (X11; Linux x86_64) '
                   'AppleWebKit/537.36 (KHTML, like Gecko) '
                   'Chrome/120.0.0.0 Safari/537.36'),
    'Referer': URL,
}
LEAID = '2511130'
STATE = 'MA'


def _extract_form_state(html):
    vs = re.search(r'__VIEWSTATE"[^>]*value="([^"]+)"', html)
    vsg = re.search(r'__VIEWSTATEGENERATOR"[^>]*value="([^"]+)"', html)
    ev = re.search(r'__EVENTVALIDATION"[^>]*value="([^"]+)"', html)
    return {
        '__VIEWSTATE': vs.group(1) if vs else '',
        '__VIEWSTATEGENERATOR': vsg.group(1) if vsg else '',
        '__EVENTVALIDATION': ev.group(1) if ev else '',
    }


def _parse_assignment(html):
    """Extract school assignments from the response HTML.
    Returns dict with 'elementary', 'middle', 'high' keys."""
    text = re.sub(r'<[^>]+>', ' ', html)
    text = re.sub(r'\s+', ' ', text)
    result = {}
    for level in ('elementary', 'middle', 'high'):
        tag = level.upper()
        m = re.search(
            rf'{tag}:\s*Walks to:\s*(.+?)(?:\s*School Website|\s*---)',
            text, re.IGNORECASE)
        if m:
            name = m.group(1).strip().rstrip('.')
            name = re.sub(r'\s*&nbsp;.*', '', name)
            result[level] = name
    return result


def _geocode_address(address, session):
    """Geocode a Springfield address using Nominatim."""
    import urllib.parse
    q = urllib.parse.quote(f'{address}, Springfield, MA')
    geo_url = (f'https://nominatim.openstreetmap.org/search'
               f'?q={q}&format=json&limit=1')
    try:
        r = session.get(geo_url, headers={
            'User-Agent': 'MLS-school-zones/1.0'
        }, timeout=10)
        data = r.json()
        if data:
            return float(data[0]['lat']), float(data[0]['lon'])
    except Exception:
        pass
    return None, None


def _match_ncessch(school_name, lat, lon):
    """Match a school name to NCES, constrained to Springfield."""
    for level in ('elementary', 'middle', 'high', 'other'):
        for radius in (4.0, 8.0):
            cands = db.schools_near(lat, lon, radius, level, 100)
            cands = [c for c in cands if c.get('leaid') == LEAID]
            hit = (best_match(school_name, cands)
                   or match_by_distinctive_token(school_name, cands))
            if hit:
                return hit['ncessch']
    return None


def main():
    import requests as req

    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--all-addresses', action='store_true',
                    help='query every address (not just one per street)')
    ap.add_argument('--delay', type=float, default=0.3,
                    help='seconds between requests')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--limit-streets', type=int, default=0,
                    help='stop after N streets (0 = all)')
    args = ap.parse_args()

    session = req.Session()

    # Step 1: Load the page and extract streets
    print('Loading boundary assignment page...')
    r = session.get(URL, headers=HEADERS, timeout=15)
    form = _extract_form_state(r.text)

    streets = re.findall(
        r'<option\s+value="(\d+)"[^>]*>([^<]+)</option>', r.text)
    print(f'Found {len(streets)} streets')

    if args.limit_streets:
        streets = streets[:args.limit_streets]

    if args.dry_run:
        print(f'Dry run: would query {len(streets)} streets')
        for val, name in streets[:10]:
            print(f'  {name} (id={val})')
        return 0

    total_addresses = 0
    total_assigned = 0
    total_geocoded = 0
    total_matched = 0
    school_hits = {}

    for si, (street_id, street_name) in enumerate(streets):
        # Step 2: Select the street (postback)
        data = {
            '__EVENTTARGET': 'cboStreet',
            '__EVENTARGUMENT': '',
            '__LASTFOCUS': '',
            **form,
            'cboStreet': street_id,
        }
        try:
            r2 = session.post(URL, data=data, headers=HEADERS, timeout=15)
        except Exception as e:
            print(f'  [{si+1}/{len(streets)}] {street_name}: ERROR {e}')
            time.sleep(args.delay)
            continue

        if r2.status_code != 200:
            print(f'  [{si+1}/{len(streets)}] {street_name}: HTTP {r2.status_code}')
            time.sleep(args.delay)
            continue

        form2 = _extract_form_state(r2.text)

        # Extract building options
        bld_section = r2.text[r2.text.index('cboBuilding'):]
        buildings = re.findall(
            r'<option\s+value="(\d+)"[^>]*>([^<]+)</option>',
            bld_section[:10000])

        if not buildings:
            time.sleep(args.delay)
            continue

        # Pick addresses: one middle address per street, or all
        if args.all_addresses:
            sample = buildings
        else:
            mid = len(buildings) // 2
            sample = [buildings[mid]]

        for bld_id, bld_num in sample:
            total_addresses += 1
            address = f'{bld_num} {street_name}'

            # Step 3: Select the building
            data2 = {
                '__EVENTTARGET': 'cboBuilding',
                '__EVENTARGUMENT': '',
                '__LASTFOCUS': '',
                **form2,
                'cboStreet': street_id,
                'cboBuilding': bld_id,
            }
            try:
                r3 = session.post(URL, data=data2, headers=HEADERS, timeout=15)
            except Exception:
                time.sleep(args.delay)
                continue

            if r3.status_code != 200:
                time.sleep(args.delay)
                continue

            assignments = _parse_assignment(r3.text)
            if not assignments:
                time.sleep(args.delay)
                continue

            total_assigned += 1
            elem = assignments.get('elementary', '')

            # Geocode the address
            lat, lon = _geocode_address(address, session)
            if lat is None:
                time.sleep(args.delay)
                continue
            total_geocoded += 1

            # Match and store for each level we got
            for level, school_name in assignments.items():
                nc = _match_ncessch(school_name, lat, lon)
                if nc:
                    total_matched += 1
                db.put_zone_sample(
                    lat, lon, nc, school_name,
                    'Springfield School District', STATE,
                    level=level,
                    source='springfield-boundary')

            school_hits[elem] = school_hits.get(elem, 0) + 1
            form2 = _extract_form_state(r3.text)
            time.sleep(args.delay)

        if (si + 1) % 25 == 0 or si == len(streets) - 1:
            print(f'  [{si+1}/{len(streets)}] {street_name}: '
                  f'{total_assigned} assigned, '
                  f'{total_geocoded} geocoded, '
                  f'{total_matched} matched')

        # Re-extract form state for next street
        form = _extract_form_state(r2.text)
        time.sleep(args.delay)

    print(f'\nDone: {total_addresses} addresses queried, '
          f'{total_assigned} got assignments, '
          f'{total_geocoded} geocoded, '
          f'{total_matched} matched NCES')
    print(f'Unique elementary schools: {len(school_hits)}')
    for name, cnt in sorted(school_hits.items(), key=lambda x: -x[1]):
        print(f'  {cnt:3d}  {name}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
