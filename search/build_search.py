#!/usr/bin/env python3
"""Build a Turista FTS4 pack from a Slovakia OSM extract (ODbL 1.0)."""
import argparse
from collections import Counter, defaultdict
import gzip
import hashlib
import math
from pathlib import Path
import shutil
import sqlite3
import unicodedata
import osmium

SCHEMA = """
CREATE TABLE places(id INTEGER PRIMARY KEY,name TEXT,detail TEXT,lat REAL,lon REAL,kind TEXT,search_name TEXT);
CREATE VIRTUAL TABLE names USING fts4(label);
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
"""
SETTLEMENTS = {"city", "town", "village", "hamlet"}
ROUTES = {"hiking", "foot", "bicycle"}
ATTR = "© OpenStreetMap contributors · ODbL 1.0"
def normalize(s):
    s = ''.join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.category(c).startswith("M")).lower()
    return ' '.join(''.join(c if unicodedata.category(c)[0] in "LN" else ' ' for c in s).split())

def address(t):
    return ' '.join(filter(None, (t.get('addr:street') or t.get('addr:place'), t.get('addr:housenumber') or t.get('addr:conscriptionnumber'))))

def label(t):
    return (t.get('name') or t.get('name:sk') or t.get('name:en')
            or next((v for k, v in t if k.startswith('name:') and v.strip()), '')
            or address(t) or (t.get('ref', '') if t.get('route') in ROUTES or t.get('information') == 'guidepost' else '')).strip()

def kind(t):
    if t.get('addr:housenumber') or t.get('addr:conscriptionnumber'):
        return 'address'
    if t.get('place'):
        return 'settlement'
    if t.get('highway') and t.get('highway') != 'bus_stop':
        return 'street'
    if t.get('tourism') or t.get('natural') or t.get('route') in ROUTES:
        return 'nature'
    return 'poi'

def position(obj):
    return (obj.lat, obj.lon) if obj.valid() else None

def vertex(nodes):
    points = [p for n in nodes if (p := position(n.location)) is not None]
    if not points:
        return None
    lat, lon = (sum(x)/len(points) for x in zip(*points))
    weight = math.cos(math.radians(lat))**2
    return min(points, key=lambda p: (p[0]-lat)**2 + (p[1]-lon)**2*weight)

def build(source, target, fixture=False):
    if target.exists():
        raise FileExistsError(target)
    cities = defaultdict(list)
    needed_nodes, needed_ways = set(), set()
    nodes, ways = {}, {}
    def bucket(p):
        return math.floor(p[0]*10), math.floor(p[1]*10)
    for o in osmium.FileProcessor(str(source)):
        if not len(o.tags):
            continue
        if o.is_node() and o.tags.get('place') in SETTLEMENTS:
            p, title = position(o.location), label(o.tags)
            if p is not None and title:
                cities[bucket(p)].append((p, title))
        elif o.is_relation() and label(o.tags):
            for m in o.members:
                if m.type == 'n':
                    needed_nodes.add(m.ref)
                elif m.type == 'w':
                    needed_ways.add(m.ref)

    def nearby(p):
        a,b = bucket(p)
        weight = math.cos(math.radians(p[0]))**2
        distance, result = 0.09**2, ''
        for x in range(a-1,a+2):
            for y in range(b-2,b+3):
                for pt, title in cities.get((x,y),()):
                    d = (pt[0]-p[0])**2 + (pt[1]-p[1])**2*weight
                    if d < distance:
                        distance, result = d, title
        return result

    counts = Counter()
    stage = target.with_suffix('.tmp')
    if stage.exists():
        raise FileExistsError(stage)
    try:
        with sqlite3.connect(stage) as db:
            db.executescript(SCHEMA)
            rows, tokens = [], []
            def flush():
                db.executemany("INSERT INTO places VALUES(?,?,?,?,?,?,?)", rows)
                db.executemany("INSERT INTO names(rowid,label) VALUES(?,?)", tokens)
                rows.clear()
                tokens.clear()

            def add(t, title, p):
                tag = kind(t)
                addr = address(t)
                locality = ' '.join(filter(None,(t.get('addr:city'),t.get('addr:suburb'),t.get('addr:postcode'))))
                near = nearby(p) if not locality and tag != 'settlement' else ''
                names = ' '.join(v for k,v in t if k.startswith('name:') or k in {'alt_name','old_name','short_name','official_name','ref'})
                detail = ' · '.join(v for v in (addr,locality or (f"V okolí: {near}" if near else ''),'Slovensko',ATTR) if v and v != title)
                counts[tag] += 1
                row = sum(counts.values())
                rows.append((row,title,detail,*p,tag,normalize(title)))
                tokens.append((row,normalize(f"{title} {names} {addr} {locality} {near}")))
                if len(rows) >= 10000:
                    flush()

            for o in osmium.FileProcessor(str(source)).with_locations():
                t = o.tags
                title = label(t) if len(t) else ''
                if o.is_node():
                    if not title and o.id not in needed_nodes:
                        continue
                    p = position(o.location)
                    if p and o.id in needed_nodes:
                        nodes[o.id] = p
                elif o.is_way():
                    if not title and o.id not in needed_ways:
                        continue
                    p = vertex(o.nodes)
                    if p and o.id in needed_ways:
                        ways[o.id] = p
                elif o.is_relation() and title:
                    ordered = sorted(o.members, key=lambda m: 0 if m.role in {'label','admin_centre'} else 1 if m.role == 'outer' else 2)
                    p = next((pt for m in ordered if (pt := (nodes if m.type == 'n' else ways if m.type == 'w' else {}).get(m.ref))),None)
                else:
                    continue
                if title and p:
                    add(t,title,p)
            flush()
            total = sum(counts.values())
            assert total and (fixture or (total >= 100000 and all(counts[k] >= 100 for k in ('address','settlement','street','nature')))), counts
            db.executemany("INSERT INTO meta VALUES(?,?)", [('schema','1'),('country','SK'),('records',str(total)),('source',ATTR)])
            db.execute("INSERT INTO names(names) VALUES('optimize')")
            assert db.execute('PRAGMA quick_check').fetchone()==('ok',)
            assert db.execute("SELECT COUNT(*) FROM places JOIN names ON places.id=names.rowid").fetchone()[0]==total
        stage.replace(target)
        print(f"{total:,} records: {dict(counts)}",flush=True)
    finally:
        stage.unlink(missing_ok=True)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('output',type=Path)
    parser.add_argument('--fixture',action='store_true')
    a=parser.parse_args()
    a.output.mkdir(parents=True,exist_ok=True)
    path=a.output/'turista-search-sk-v1.db'
    build(a.source,path,a.fixture)
    h=hashlib.sha256()
    with path.open('rb') as src:
        for chunk in iter(lambda: src.read(1048576), b''):
            h.update(chunk)
    with path.open('rb') as src, path.with_suffix('.db.gz').open('wb') as fout:
        with gzip.GzipFile(filename='',fileobj=fout,mode='wb',mtime=0,compresslevel=6) as out:
            shutil.copyfileobj(src,out)
    path.with_suffix('.db.gz.sha256').write_text(h.hexdigest()+'\n',encoding='ascii')

if __name__ == '__main__':
    main()
