#!/usr/bin/env python3
"""Ingest MA municipal property tax rates from DLS-aggregated GeoJSON.

Source: joeshimkus.com/Scripts/Data/MA/MA-Tax-Rates-{year}.json
(aggregates MA DOR Division of Local Services certified rates)

Usage:
    python scripts/ingest_tax_rates.py                  # download + ingest FY2026
    python scripts/ingest_tax_rates.py --year 2025      # specific fiscal year
    python scripts/ingest_tax_rates.py --file rates.json # local file
"""

import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import db

URL_TEMPLATE = 'https://joeshimkus.com/Scripts/Data/MA/MA-Tax-Rates-{year}.json'


def fetch_rates(year: int) -> list:
    url = URL_TEMPLATE.format(year=year)
    print(f'Downloading {url} ...')
    req = urllib.request.Request(url, headers={'User-Agent': 'MLS-school-search/1.0'})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    return data['features']


def parse_features(features: list, year: int) -> list:
    rows = []
    for f in features:
        p = f['properties']
        rows.append({
            'state': 'MA',
            'municipality': p['NAME'],
            'fiscal_year': year,
            'res_rate': p.get('RES'),
            'comm_rate': p.get('COMM'),
            'avg_value': p.get('VAL'),
            'avg_bill': p.get('BILL'),
        })
    return rows


def main():
    parser = argparse.ArgumentParser(description='Ingest MA property tax rates')
    parser.add_argument('--year', type=int, default=2026, help='Fiscal year (default 2026)')
    parser.add_argument('--file', help='Local GeoJSON file instead of downloading')
    args = parser.parse_args()

    if args.file:
        with open(args.file) as f:
            data = json.load(f)
        features = data['features']
    else:
        features = fetch_rates(args.year)

    rows = parse_features(features, args.year)
    n = db.upsert_tax_rates(rows)
    print(f'Ingested {n} tax rates for FY{args.year}')

    rates = sorted(rows, key=lambda r: r['res_rate'])
    print(f'\nLowest:  {rates[0]["municipality"]} ${rates[0]["res_rate"]}/1000')
    print(f'Highest: {rates[-1]["municipality"]} ${rates[-1]["res_rate"]}/1000')
    print(f'Median:  {rates[len(rates)//2]["municipality"]} ${rates[len(rates)//2]["res_rate"]}/1000')


if __name__ == '__main__':
    main()
