#!/usr/bin/env python3
"""Index of standing water in Bulgaria (reservoirs, lakes, fish ponds, ponds, basins) from OpenStreetMap.

Writes data/waters.json: one compact row per water body
  [name, type, lng, lat, west, south, east, north, area_ha, osm_ref, extra]
where extra holds fishing/access/fee/operator/intermittent tags when present.
Runs from the hourly gauges workflow but only refreshes when the file is older than 30 days.
Data © OpenStreetMap contributors (ODbL).
"""
import json, math, os, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'data', 'waters.json')
OVERPASS = ['https://overpass-api.de/api/interpreter', 'https://overpass.private.coffee/api/interpreter']
UA = 'trout-map water index (+https://github.com/chefhacks/trout-map)'
SKIP_WATER = {'river', 'canal', 'stream', 'ditch', 'drain', 'wastewater', 'reflecting_pool', 'moat', 'lock', 'fountain', 'stream_pool', 'tidal'}
KEEP_TAGS = ('fishing', 'access', 'fee', 'operator', 'intermittent', 'seasonal', 'salt', 'description')


def fresh():
    try:
        j = json.load(open(OUT, encoding='utf-8'))
        age = time.time() - datetime.fromisoformat(j['generated']).timestamp()
        return age < 30 * 86400 and len(j.get('w', [])) > 100
    except Exception:
        return False


def kind(t, name, ha):
    w, n = t.get('water', ''), name.lower()
    if t.get('landuse') == 'aquaculture' or w in ('fishpond',) or 'рибарник' in n:
        return 'fishpond'
    if w == 'reservoir' or t.get('landuse') == 'reservoir' or 'язовир' in n or n.startswith('яз.') or 'микроязовир' in n:
        return 'reservoir'
    if w in ('basin',) or t.get('landuse') == 'basin':
        return 'basin'
    if w in ('lake', 'oxbow', 'lagoon'):
        return {'oxbow': 'oxbow', 'lagoon': 'lagoon'}.get(w, 'lake')
    if w == 'pond':
        return 'pond'
    if 'езеро' in n:
        return 'lake'
    return 'lake' if ha >= 10 else 'pond'


def main():
    if fresh() and '--force' not in sys.argv:
        print('waters.json is fresh; skipping')
        return 0
    q = ('[out:json][timeout:300][maxsize:536870912];area["ISO3166-1"="BG"][admin_level=2]->.a;'
         '(nwr["natural"="water"](area.a);nwr["landuse"~"^(reservoir|basin|aquaculture)$"](area.a);nwr["water"~"^(reservoir|fishpond|pond|lake|basin|oxbow|lagoon)$"](area.a););'
         'out tags bb;')
    data, last = None, None
    status = {'run': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'errors': []}
    for ep in OVERPASS * 3:  # a few rounds, backing off; Overpass is busy at times
        if data is not None:
            break
        if status['errors']:
            time.sleep(min(60, 15 * len(status['errors'])))
        try:
            req = urllib.request.Request(ep, data=urllib.parse.urlencode({'data': q}).encode(), headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=400) as r:
                data = json.loads(r.read())
        except Exception as e:
            last = e
            body = ''
            try:
                body = e.read().decode('utf-8', 'replace')[:400]
            except Exception:
                pass
            status['errors'].append(f'{ep}: {type(e).__name__}: {e} {body}'[:600])
            print('overpass failed', ep, e, body, flush=True)
    if data is not None and data.get('remark'):
        status['errors'].append('remark: ' + str(data['remark'])[:400])
    status['elements'] = len((data or {}).get('elements', []))
    json.dump(status, open(os.path.join(ROOT, 'data', 'waters_status.json'), 'w'), indent=1)
    if data is None or not data.get('elements'):
        print('ERROR no data', last)
        return 0  # keep the old file; don't fail the gauge job
    rows, seen = [], set()
    for el in data.get('elements', []):
        t, b = el.get('tags') or {}, el.get('bounds')
        c = {'lon': (b['minlon'] + b['maxlon']) / 2, 'lat': (b['minlat'] + b['maxlat']) / 2} if b else None
        if not c or el['type'] == 'node':
            continue
        if t.get('water') in SKIP_WATER or t.get('leisure') == 'swimming_pool' or t.get('waterway'):
            continue
        if t.get('landuse') == 'aquaculture' and t.get('natural') != 'water' and t.get('water') != 'fishpond':
            continue  # in Bulgaria these are mostly marine farming zones off the coast
        ref = el['type'][0] + str(el['id'])
        if ref in seen:
            continue
        seen.add(ref)
        lat0 = (b['minlat'] + b['maxlat']) / 2
        wm = (b['maxlon'] - b['minlon']) * 111320 * math.cos(math.radians(lat0))
        hm = (b['maxlat'] - b['minlat']) * 110574
        ha = round(wm * hm * 0.6 / 1e4, 1)          # bounding box × typical fill, rough
        name = (t.get('name') or t.get('name:bg') or '').strip()
        k = kind(t, name, ha)
        if not name and ha < 0.3 and k != 'fishpond':
            continue                                 # skip tiny unnamed ponds and puddles
        extra = {x: str(t[x])[:80] for x in KEEP_TAGS if t.get(x)}
        rows.append([name, k, round(c['lon'], 5), round(c['lat'], 5), round(b['minlon'], 4), round(b['minlat'], 4),
                     round(b['maxlon'], 4), round(b['maxlat'], 4), ha, ref, extra or 0])
    rows.sort(key=lambda r: -r[8])
    out = {'generated': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'source': '© OpenStreetMap contributors (ODbL), via Overpass',
           'fields': ['name', 'type', 'lng', 'lat', 'w', 's', 'e', 'n', 'ha', 'osm', 'tags'], 'w': rows}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(OUT + '.tmp', OUT)
    from collections import Counter
    print('waters', len(rows), 'named', sum(1 for r in rows if r[0]), dict(Counter(r[1] for r in rows)), 'bytes', os.path.getsize(OUT))
    return 0


if __name__ == '__main__':
    sys.exit(main())
