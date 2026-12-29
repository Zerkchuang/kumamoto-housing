"""Conservative photo evidence for duplicate sale listings; retain source history."""
import io
import json
import re
import time
import unicodedata
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageOps, ImageStat

VERSION = 1
SKIP = re.compile(r'間取|間取り|区画|配置図|地図|示意|平面|格局|公設|共用|予想|イメージ|施工例|同仕様|参考|設備|構造|仕様|コンビニ|スーパー|病院|幼稚園|保育園|小学校|中学校|駅|公園|交通|周辺|環境|logo|banner|map|floorplan|no.?image', re.I)
HOSTS = ('suumo.jp', 'suumo.com', 'athome.co.jp', 'athome.jp', 'homes.co.jp',
         'homes.jp', 'yungching.com.tw', 'sinyi.com.tw', 'singfujia.com',
         'houseprice.tw', '591.com.tw', 'anesis.co.jp', 'e-blooming.com',
         'heim-k.com', 'sekisuihouse.co.jp', 'mirai-identity.com')


def norm(v):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(v or ''))).replace('臺', '台')


def approved(url):
    p = urlparse(url)
    return (p.scheme == 'https' and not p.username and not p.password and
            p.port in (None, 443) and any(p.hostname == h or (p.hostname or '').endswith('.'+h) for h in HOSTS))


def extract_photos(html, url):
    soup = BeautifulSoup(html, 'html.parser')
    # Never use generic image search or recommendation cards as evidence.
    for node in soup.select('header,footer,nav,.recommend,.recommendation,.related,.similar'):
        node.decompose()
    candidates = []
    for node in soup.select('meta[property="og:image"],meta[name="twitter:image"]'):
        candidates.append((node.get('content', ''), ''))
    for box in soup.select('.objectview,.property_view_object,.property_view_main,.property_view_image,.gallery,.photo-gallery,.slick-slider,.case-photo,.house-photo,.carousel_item-object-inner,.jscNyroModal'):
        for img in box.select('img'):
            candidates.append((img.get('data-src') or img.get('data-original') or img.get('src') or img.get('rel', ''), img.get('alt', '')))
    node = soup.find('script', id='__NEXT_DATA__')
    if node:
        try:
            detail = json.loads(node.string)['props']['pageProps']['detailAPI']['detail']
            def gallery(value, key=''):
                if isinstance(value, dict):
                    for k,v in value.items():
                        if not re.search(r'recommend|related|similar',k,re.I): gallery(v,key+' '+k)
                elif isinstance(value, list):
                    for v in value: gallery(v,key)
                elif isinstance(value,str) and re.search(r'photo|image|img|pic',key,re.I):
                    candidates.append((value,key))
            gallery(detail)
        except (ValueError,KeyError,TypeError): pass
    result = []
    for raw, label in candidates:
        if SKIP.search(label+' '+raw):
            continue
        absolute = urljoin(url, raw)
        if approved(absolute) and absolute not in result:
            result.append(absolute)
    return result[:6]


def fingerprint(data):
    with Image.open(io.BytesIO(data)) as image:
        if image.width < 160 or image.height < 120 or image.width*image.height > 24_000_000:
            return None
        image = ImageOps.exif_transpose(image).convert('RGB')
        # Exclude watermarks around the edges, then normalize scale.
        w, h = image.size
        image = image.crop((w*.08, h*.08, w*.92, h*.92))
        gray = ImageOps.grayscale(image).resize((9, 8), Image.Resampling.LANCZOS)
        if ImageStat.Stat(gray).stddev[0] < 12:
            return None  # blank placeholders and simple logos
        values = list(gray.get_flattened_data())
        bits = 0
        for y in range(8):
            for x in range(8):
                bits = bits*2 + (values[y*9+x] > values[y*9+x+1])
        colors = [round(v) for v in ImageStat.Stat(image.resize((1, 1))).mean]
        return {'hash': f'{bits:016x}', 'color': colors, 'ratio': round(w/h, 2)}


def similar(a, b):
    try:
        return ((int(a['hash'], 16)^int(b['hash'], 16)).bit_count() <= 2 and
                max(abs(x-y) for x,y in zip(a['color'],b['color'])) <= 12 and
                abs(a['ratio']-b['ratio']) <= .04)
    except (KeyError, ValueError, TypeError):
        return False


def number(row, *keys):
    for key in keys:
        try:
            n = float(row.get(key) or 0)
            if n > 0:
                return n
        except (ValueError, TypeError):
            pass
    return None


def same_home(a, b):
    address = norm(a.get('address'))
    if not address or address != norm(b.get('address')):
        return False
    # Different lots, condo floors and unit numbers must never share a record.
    unit = lambda r: re.search(r'(\d+)\s*(?:号棟|号地|號棟|號地|號戶)', norm(r.get('title') or r.get('name')))
    ua, ub = unit(a), unit(b)
    if ua and ub and ua[1] != ub[1]:
        return False
    condo = any('condo' in str(r.get('property_type','')) or r.get('type') == '大樓' for r in (a,b))
    if condo:
        # Shared exterior photos identify a building, not an apartment.
        if not a.get('unit_number') or a.get('unit_number') != b.get('unit_number'):
            return False
    for keys in [('building_area','building_ping','building','build'), ('land_area','land_ping','land')]:
        x,y = number(a,*keys),number(b,*keys)
        if x is None or y is None or abs(x-y) > .02:
            return False
    for key in ('layout','rooms','build_year','year','floorText','unit_number'):
        if a.get(key) and b.get(key) and norm(a[key]) != norm(b[key]):
            return False
    matches, used, distinct = 0, set(), []
    for x in a.get('photo_fingerprints', []):
        if any(similar(x, old) for old in distinct):
            continue
        distinct.append(x)
        for i,y in enumerate(b.get('photo_fingerprints', [])):
            if i not in used and similar(x,y):
                matches += 1; used.add(i); break
    # Two independently matching actual photos plus dimensions/address.
    # One photo only when the full house number is disclosed on both pages.
    full_address = bool(re.search(r'\d+(?:[-番]\d+|號)', address))
    return matches >= 2 or matches == 1 and full_address and not condo


def deduplicate(rows, previous=None, fetcher=requests.get, seconds=90, max_requests=100, fetch_missing=False):
    previous = previous or {}
    old = {r['url']: r for r in previous.get('photo_records', []) if r.get('url')}
    deadline, calls, failures = time.monotonic()+seconds, 0, 0
    image_cache = {}
    for row in rows:
        prior = old.get(row.get('url'), {})
        if prior.get('photo_fingerprints') and not row.get('photo_fingerprints'):
            # Evidence is useful only while the address and dimensions still agree.
            stable = all(norm(row.get(k)) == norm(prior.get(k)) for k in ('address','building_area','land_area','building_ping','land_ping','build_year','layout'))
            if stable:
                row['photo_fingerprints'] = prior['photo_fingerprints']
        if row.get('photo_fingerprints'):
            continue
        photos = row.get('photo_urls', [])
        if fetch_missing and not photos and approved(row.get('url','')) and calls < max_requests and time.monotonic() < deadline:
            try:
                calls += 1
                r = fetcher(row['url'], timeout=8, allow_redirects=False)
                r.raise_for_status()
                photos = extract_photos(r.text, row['url']) if r.status_code == 200 else []
            except (requests.RequestException, ValueError):
                failures += 1
        row['photo_fingerprints'] = []
        for url in photos[:3]:
            if calls >= max_requests or time.monotonic() >= deadline:
                break
            if not approved(url):
                continue
            try:
                if url not in image_cache:
                    calls += 1
                    r = fetcher(url, timeout=8, allow_redirects=False, stream=True)
                    try:
                        r.raise_for_status()
                        if r.status_code != 200 or not r.headers.get('content-type','').startswith('image/'):
                            continue
                        data = bytearray()
                        for chunk in r.iter_content(65536):
                            data.extend(chunk)
                            if len(data) > 5_000_000:
                                raise ValueError('photo too large')
                        image_cache[url] = fingerprint(data)
                    finally:
                        r.close()
                if image_cache.get(url):
                    row['photo_fingerprints'].append(image_cache[url])
            except (requests.RequestException, ValueError, OSError, Image.DecompressionBombError):
                failures += 1
    groups = []
    for row in rows:
        # Complete linkage prevents a chain of uncertain pairs merging separate homes.
        group = next((g for g in groups if all(same_home(row,x) for x in g)), None)
        if group is None:
            groups.append([row])
        else:
            group.append(row)
    unique, removed = [], []
    for group in groups:
        representative = next((r for r in group if old.get(r.get('url'),{}).get('dedup_primary')), group[0])
        unique.append(representative)
        representative.pop('duplicate_of', None)
        representative['dedup_primary'] = True
        representative['alternate_listings'] = [{k:r.get(k) for k in ('url','title','source','current_price','price_twd','checked_at')} for r in group if r is not representative]
        for row in group:
            if row is not representative:
                row['duplicate_of'] = representative['url']
                row['dedup_primary'] = False
                removed.append(row)
    current = {r['url']: r for r in rows if r.get('url')}
    evidence = {**old, **current}
    return unique, {'version':VERSION, 'removed_count':len(removed), 'duplicates':removed,
                    'photo_records':list(evidence.values()), 'requests':calls,
                    'failures':failures, 'unverified_count':sum(not r.get('photo_fingerprints') for r in rows)}
