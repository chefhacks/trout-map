#!/usr/bin/env python3
"""Fetch river gauges and dam releases for the rivers page.

Sources
- MOEW Iskar basin real-time system (СУВ-БРИ): public ArcGIS map service
  (stations: level, discharge, warning thresholds; reservoirs: daily inflow/outflow).
  Open data, free to view and download: https://suvbri.moew.government.bg/otvoreni-danni
- NIMH (НИМХ) open data: daily 08:00 stage and discharge for operational stations.
  https://info.meteo.bg/openData/ (reuse allowed with attribution to NIMH; data here is processed)
- Station coordinates: NIMH hydrometric station register (PDF on hydro.bg).
- Dam locations: OpenStreetMap via Overpass (cached).

Writes data/gauges.json (latest values), data/gauge_history.json (rolling history)
and data/fetch_status.json (what worked). Standard library only, plus pdftotext.
"""
import csv, io, json, math, os, re, subprocess, sys, time, unicodedata, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
SUV = 'https://gis.suvbri.moew.government.bg/arcgis/rest/services/SUVBRI_DASHBOARD/Dash_Public/MapServer'
NIMH_CSV = 'https://info.meteo.bg/openData/static/hydro/maps/WEB_stations_HYDRO{d}.csv'
NIMH_META = 'https://info.meteo.bg/openData/static/rekiDataConstB.txt'
NIMH_REG = 'https://hydro.bg/bg/data/Registar_XMC_NIMH_2025.pdf'
OVERPASS = ['https://overpass-api.de/api/interpreter', 'https://overpass.private.coffee/api/interpreter']
UA = 'trout-map gauge fetcher (+https://github.com/chefhacks/trout-map)'
SOFIA = timezone(timedelta(hours=2))  # only used to pick "today" for file names
SUV_RES = {}  # reservoir points published by the Iskar system, by normalised name
# names in the МОСВ table that OpenStreetMap knows under another name
ALIAS = {'георги трайков': 'цонево', 'панчарево': 'панчаревско', 'г беглик ш поляна': 'голям беглик', 'белмекен чаира': 'белмекен',
         'водопр искър': 'искър', 'ал стамболийски': 'александър стамболийски', 'ст кладенец': 'студен кладенец'}
status = {'run': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'steps': {}, 'errors': []}


def log(step, **kw):
    status['steps'][step] = kw
    print(step, json.dumps(kw, ensure_ascii=False)[:400], flush=True)


def err(step, e):
    msg = f'{step}: {type(e).__name__}: {e}'
    status['errors'].append(msg[:400])
    print('ERROR', msg, flush=True)


def get(url, data=None, timeout=60, tries=3):
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 404, b''
            last = e
        except Exception as e:  # network hiccups
            last = e
        time.sleep(3 * (k + 1))
    raise last


def text(b):
    for enc in ('utf-8-sig', 'cp1251'):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            pass
    return b.decode('utf-8', 'replace')


def num(s):
    if s is None:
        return None
    s = str(s).strip().replace(' ', '').replace(' ', '')
    if not s or s.lower() in ('n.a.', 'na', 'n/a', '-', '--', 'null', 'none'):
        return None
    s = s.replace(',', '.')
    try:
        v = float(s)
    except ValueError:
        return None
    if v <= -998:  # -999 sentinel
        return None
    return v


def norm(s):
    """Normalise a Bulgarian name for matching: lowercase Cyrillic, no prefixes/punctuation."""
    s = unicodedata.normalize('NFKC', str(s or '')).lower()
    # Latin look-alikes that sneak into Cyrillic names
    s = s.translate(str.maketrans('aceopxykmtbh', 'асеорхукмтвн'))
    s = re.sub(r'\b(р|река|яз|язовир|с|гр)\.?\s', ' ', s + ' ')
    s = re.sub(r'[„“"\'«»().,;:–—-]', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


# ---------------------------------------------------------------- СУВ-БРИ (Iskar)
def suvbri():
    gauges, dams = [], []
    global SUV_RES
    q = urllib.parse.urlencode({'where': '1=1', 'outFields': '*', 'returnGeometry': 'true', 'outSR': '4326', 'f': 'json'})
    st, b = get(f'{SUV}/0/query?{q}')
    j = json.loads(b)
    if 'error' in j:
        raise RuntimeError(j['error'])
    for f in j.get('features', []):
        a, g = f.get('attributes', {}), f.get('geometry') or {}
        name = (a.get('stationname') or '').strip()
        if name.startswith('яз.') or 'Qz_' in str(a.get('shortcode') or ''):
            if g.get('x') is not None:
                SUV_RES[norm(name)] = [round(g['x'], 5), round(g['y'], 5)]
            continue  # reservoir values come from the reservoir table
        h, qv = num(a.get('waterstand')), num(a.get('waterquantity'))
        thr = [num(a.get('yellowflowtreshold')), num(a.get('orangeflowtreshold')), num(a.get('redflowtreshold'))]
        lthr = [num(a.get('level_yellow')), num(a.get('level_orange')), num(a.get('level_red'))]
        if h is None and qv is None and not any(thr) and not any(lthr):
            continue  # rain-only station
        if g.get('x') is None:
            continue
        river, place = split_station(name)
        gauges.append({
            'id': 's' + str(a.get('stationnumber') or a.get('objectid')).split('/')[0].strip(),
            'num': str(a.get('stationnumber') or '').strip(), 'src': 'suvbri', 'name': name, 'river': river, 'place': place,
            'lng': round(g['x'], 5), 'lat': round(g['y'], 5),
            't': a.get('datetime'), 'h': h, 'q': qv, 'rain': num(a.get('precipitation')), 'rt': a.get('d1'),
            'qthr': thr if any(thr) else None, 'hthr': lthr if any(lthr) else None,
            'st': a.get('flowtresholdstatus')
        })
    log('suvbri_stations', features=len(j.get('features', [])), gauges=len(gauges),
        with_q=sum(1 for x in gauges if x['q'] is not None), newest=max([x['t'] or 0 for x in gauges] or [0]))

    q = urllib.parse.urlencode({'where': '1=1', 'outFields': '*', 'orderByFields': 'todate DESC', 'resultRecordCount': '400', 'f': 'json'})
    st, b = get(f'{SUV}/1/query?{q}')
    j = json.loads(b)
    if 'error' in j:
        raise RuntimeError(j['error'])
    seen = {}
    for f in j.get('features', []):
        a = f.get('attributes', {})
        nm = (a.get('objectname') or '').strip()
        if not nm or nm in seen:
            continue
        seen[nm] = 1
        dams.append({'name': nm, 't': a.get('todate'), 'pct': num(a.get('percentagetotalcapacity')),
                     'vol': num(a.get('availablecapacity')), 'cap': num(a.get('totalcapacity')),
                     'qin': num(a.get('averagedailytributary')), 'qout': num(a.get('averagedailydrain')),
                     'spill': num(a.get('overflow')), 'dvol': num(a.get('differencepreviousday')),
                     'level': num(a.get('elevationwaterlevel'))})
    newest = max([d['t'] or 0 for d in dams] or [0])
    dams = [d for d in dams if d['t'] and newest - d['t'] < 10 * 864e5]  # drop long-stale reservoirs
    log('suvbri_dams', rows=len(j.get('features', [])), dams=len(dams), newest=newest)
    return gauges, dams


def split_station(name):
    n = re.sub(r'^р\.\s*', '', name).strip()
    m = re.match(r'^(.*?)\s*\((.*)\)\s*$', n)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    parts = re.split(r'\s*[-–]\s*', n, maxsplit=1)
    return (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else (n, '')


# ---------------------------------------------------------------- NIMH open data
def nimh_meta():
    st, b = get(NIMH_META)
    t = text(b)
    lines = [l for l in t.splitlines() if l.strip()]
    delim = max(['\t', ';', ','], key=lambda d: lines[0].count(d))
    rows = list(csv.reader(lines, delimiter=delim))
    head = [h.strip() for h in rows[0]]
    meta = {}
    for r in rows[1:]:
        if len(r) < 4:
            continue
        rec = dict(zip(head, [c.strip() for c in r]))
        sid = re.sub(r'\D', '', rec.get('№ ХМС', r[1]))
        if not sid:
            continue
        col = lambda pre: next((rec[k] for k in rec if k.replace(' ', '').lower().startswith(pre)), None)
        vals = [num(col('qmin')), num(col('qср')), num(col('qmax'))]
        meta[sid] = {'basin': rec.get('БАСЕЙН', r[0]), 'river': rec.get('РЕКА', r[2]), 'place': rec.get('МЕСТОПОЛОЖЕНИЕ', r[3]),
                     'qmin': vals[0], 'qmean': vals[1], 'qmax': vals[2]}
    log('nimh_meta', stations=len(meta), header=head)
    return meta


def nimh_day():
    today = datetime.now(SOFIA).date()
    for back in range(0, 6):
        d = today - timedelta(days=back)
        st, b = get(NIMH_CSV.format(d=d.strftime('%Y%m%d')))
        if st == 404 or not b.strip():
            continue
        t = text(b)
        lines = [l for l in t.splitlines() if l.strip()]
        delim = max([';', ',', '\t'], key=lambda c: lines[0].count(c))
        rows = list(csv.reader(lines, delimiter=delim))
        head = [h.strip() for h in rows[0]]
        out = {}
        for r in rows[1:]:
            rec = dict(zip(head, r))
            sid = re.sub(r'\D', '', rec.get('N', r[0]))
            if sid:
                out[sid] = {'h': num(rec.get('H')), 'q': num(rec.get('Q')), 'dh': num(rec.get('dH')),
                            'c1': (rec.get('condition1') or '').strip() or None, 'c2': (rec.get('condition2') or '').strip() or None}
        log('nimh_day', date=d.isoformat(), stations=len(out), header=head, with_q=sum(1 for v in out.values() if v['q'] is not None))
        return d, out
    raise RuntimeError('no NIMH file in the last 6 days')


def nimh_coords(cache):
    """Station coordinates from the NIMH register PDF (cached for 30 days)."""
    if cache.get('parsed') and time.time() - cache['parsed'] < 30 * 86400 and len(cache.get('st', {})) > 20:
        return cache
    st, b = get(NIMH_REG, timeout=120)
    if st == 404:
        raise RuntimeError('register PDF not found')
    pdf = os.path.join('/tmp', 'nimh_reg.pdf')
    open(pdf, 'wb').write(b)
    txt = subprocess.run(['pdftotext', '-layout', pdf, '-'], capture_output=True, text=True, check=True).stdout
    found = {}
    for line in txt.splitlines():
        ids = re.findall(r'(?<![\d.,])(\d{5})(?![\d.,])', line)
        nums = [float(x.replace(',', '.')) for x in re.findall(r'(?<!\d)(\d{2}[.,]\d{3,6})(?!\d)', line)]
        lons = [v for v in nums if 22.2 <= v <= 28.7]
        lats = [v for v in nums if 41.2 <= v <= 44.3]
        if ids and lons and lats:
            found[ids[0]] = [round(lons[-1], 5), round(lats[-1], 5)]
    cache = {'parsed': time.time(), 'source': NIMH_REG, 'st': found}
    log('nimh_register', stations_with_coords=len(found), sample=dict(list(found.items())[:3]))
    return cache


# ---------------------------------------------------------------- dam locations (OSM)
def dam_locations(names, cache):
    have = cache.setdefault('loc', {})
    missing = [n for n in names if not have.get(n)]
    for n in missing:
        have.pop(n, None)
    if not missing and time.time() - cache.get('osm_t', 0) < 30 * 86400:
        return cache
    if not cache.get('osm') or time.time() - cache.get('osm_t', 0) > 30 * 86400:
        q = ('[out:json][timeout:120];area["ISO3166-1"="BG"][admin_level=2]->.a;'
             '(way["water"="reservoir"]["name"](area.a);relation["water"="reservoir"]["name"](area.a);'
             'way["landuse"="reservoir"]["name"](area.a);relation["landuse"="reservoir"]["name"](area.a);'
             'way["waterway"="dam"]["name"](area.a););out center tags;')
        last = None
        for ep in OVERPASS:
            try:
                st, b = get(ep, data=urllib.parse.urlencode({'data': q}).encode(), timeout=180, tries=2)
                els = json.loads(b).get('elements', [])
                cache['osm'] = [[e['tags'].get('name', ''), e['tags'].get('name:bg', ''), round(e['center']['lon'], 5), round(e['center']['lat'], 5)]
                                for e in els if e.get('center') and e.get('tags')]
                cache['osm_t'] = time.time()
                break
            except Exception as e:
                last = e
        if not cache.get('osm'):
            raise last or RuntimeError('overpass failed')
    osm = [(norm(a) + ' | ' + norm(b), lon, lat) for a, b, lon, lat in cache['osm']]
    for n in names:
        if n in have and have[n]:
            continue
        key0 = norm(n)
        if key0 in SUV_RES:
            have[n] = SUV_RES[key0]; continue
        toks = [t for t in ALIAS.get(key0, key0).split() if t]
        best = None
        for key, lon, lat in osm:
            words = key.replace('|', ' ').split()
            stem = lambda t: t.rstrip('.') if len(t) <= 4 else t[:max(5, len(t) - 2)]
            ok = all(any(w == t.rstrip('.') or w.startswith(stem(t)) for w in words) for t in toks)
            if ok and toks:
                score = len(key)  # shortest matching name is usually the reservoir itself
                if not best or score < best[0]:
                    best = (score, lon, lat)
        have[n] = [best[1], best[2]] if best else None
    log('dam_locations', osm_objects=len(cache['osm']), matched=sum(1 for n in names if have.get(n)), unmatched=[n for n in names if not have.get(n)][:20])
    return cache


# ---------------------------------------------------------------- main
def load(name, default):
    try:
        return json.load(open(os.path.join(DATA, name), encoding='utf-8'))
    except Exception:
        return default


def save(name, obj, compact=True):
    p = os.path.join(DATA, name)
    with open(p + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':') if compact else None, indent=None if compact else 1)
    os.replace(p + '.tmp', p)


def main():
    os.makedirs(DATA, exist_ok=True)
    prev = load('gauges.json', {})
    hist = load('gauge_history.json', {})
    regc = load('nimh_stations.json', {})
    damc = load('dam_locations.json', {})
    gauges, dams = [], []

    try:
        sg, dams = suvbri()
        gauges += sg
    except Exception as e:
        err('suvbri', e)
        gauges += [g for g in prev.get('gauges', []) if g.get('src') == 'suvbri']
        dams = prev.get('dams', [])

    try:
        meta = nimh_meta()
        day, vals = nimh_day()
        try:
            regc = nimh_coords(regc)
        except Exception as e:
            err('nimh_register', e)
        coords = regc.get('st', {})
        t08 = int(datetime(day.year, day.month, day.day, 6, 0, tzinfo=timezone.utc).timestamp() * 1000)  # 08:00 EET
        nocoord = []
        for sid in sorted(set(meta) | set(vals)):
            m, v = meta.get(sid, {}), vals.get(sid, {})
            c = coords.get(sid)
            if not c:
                nocoord.append(sid)
                continue
            rv = re.sub(r'^р\.\s*', '', m.get('river', '')).strip()
            pl = re.sub(r'^(с|гр|к|м|х)\.\s*', '', m.get('place', '')).strip()
            gauges.append({'id': 'n' + sid, 'num': sid, 'src': 'nimh', 'name': f"{rv} – {pl}".strip(' –') or sid,
                           'river': rv, 'place': pl, 'basin': m.get('basin', ''),
                           'lng': c[0], 'lat': c[1], 't': t08 if v else None, 'h': v.get('h'), 'q': v.get('q'), 'dh': v.get('dh'),
                           'c1': v.get('c1'), 'c2': v.get('c2'), 'qmin': m.get('qmin'), 'qmean': m.get('qmean'), 'qmax': m.get('qmax')})
        log('nimh_merge', mapped=sum(1 for g in gauges if g['src'] == 'nimh'), no_coords=nocoord[:40])
    except Exception as e:
        err('nimh', e)
        gauges += [g for g in prev.get('gauges', []) if g.get('src') == 'nimh']

    # same station in both sources: keep the Iskar system's (more frequent) reading, add NIMH's long-term flows
    by_num = {}
    for g in gauges:
        if g['src'] == 'nimh':
            by_num[g['num']] = g
    merged = []
    for g in gauges:
        if g['src'] == 'suvbri' and g['num'] in by_num:
            n = by_num.pop(g['num'])
            for k in ('qmin', 'qmean', 'qmax', 'basin'):
                g[k] = n.get(k)
            g['nimh'] = {'t': n['t'], 'h': n['h'], 'q': n['q'], 'dh': n['dh']}
            if g['q'] is None and n['q'] is not None:
                g.update({'t': n['t'], 'h': n['h'], 'q': n['q'], 'dh': n['dh']})
        if g['src'] == 'nimh' and g['num'] not in by_num:
            continue  # already merged into an Iskar-system gauge
        merged.append(g)
    gauges = merged

    # rolling history: [time_ms, q, h]; 120 days for daily NIMH, 21 days for hourly Iskar data
    now = time.time() * 1000
    for g in gauges:
        if not g.get('t') or (g.get('q') is None and g.get('h') is None):
            continue
        s = hist.setdefault(g['id'], [])
        if not s or s[-1][0] != g['t']:
            s.append([g['t'], g.get('q'), g.get('h')])
        keep = 120 if g['src'] == 'nimh' else 21
        hist[g['id']] = [p for p in s if now - p[0] < keep * 864e5][-2000:]
        # change over ~24 h for the Iskar gauges (NIMH gives dH directly)
        if g.get('dh') is None and g['src'] == 'suvbri':
            old = [p for p in hist[g['id']] if 20 * 3.6e6 <= g['t'] - p[0] <= 30 * 3.6e6 and p[2] is not None]
            if old and g.get('h') is not None:
                g['dh'] = round(g['h'] - old[0][2], 1)
            oldq = [p for p in hist[g['id']] if 20 * 3.6e6 <= g['t'] - p[0] <= 30 * 3.6e6 and p[1] is not None]
            if oldq and g.get('q') is not None:
                g['q24'] = oldq[0][1]

    try:
        damc = dam_locations([d['name'] for d in dams], damc)
        for d in dams:
            loc = damc['loc'].get(d['name'])
            if loc:
                d['lng'], d['lat'] = loc
    except Exception as e:
        err('dam_locations', e)
        for d in dams:
            loc = damc.get('loc', {}).get(d['name'])
            if loc:
                d['lng'], d['lat'] = loc

    out = {'generated': datetime.now(timezone.utc).isoformat(timespec='seconds'),
           'sources': {'suvbri': 'МОСВ, Система за управление на водите в басейна на р. Искър (suvbri.moew.government.bg), open data',
                       'nimh': 'НИМХ, отворени данни (info.meteo.bg/openData), processed', 'dams': 'МОСВ СУВ-БРИ reservoir table; locations © OpenStreetMap contributors'},
           'gauges': gauges, 'dams': dams}
    save('gauges.json', out)
    save('gauge_history.json', hist)
    save('nimh_stations.json', regc, compact=False)
    save('dam_locations.json', damc)
    status['summary'] = {'gauges': len(gauges), 'with_q': sum(1 for g in gauges if g.get('q') is not None),
                         'suvbri': sum(1 for g in gauges if g['src'] == 'suvbri'), 'nimh': sum(1 for g in gauges if g['src'] == 'nimh'),
                         'dams': len(dams), 'dams_located': sum(1 for d in dams if 'lng' in d)}
    save('fetch_status.json', status, compact=False)
    print('SUMMARY', status['summary'], 'errors', len(status['errors']))
    # fail the job only if nothing at all came through
    return 0 if gauges else 1


if __name__ == '__main__':
    sys.exit(main())
