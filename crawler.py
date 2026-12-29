import re
import json
import sys
import sqlite3
import unicodedata
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urljoin, urlparse, unquote

import requests
from bs4 import BeautifulSoup
from amenities import extract_amenities
from photo_dedup import extract_photos, deduplicate


HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1",
    "Accept-Language": "ja-JP,ja;q=0.9",
}
DB_NAME = "kumamoto_properties.db"
# Budget: TWD 15,000,000 / 0.2055 TWD per JPY; reference 2026-09-20.
MAX_PRICE = 72992700
MAX_AGE_YEARS = 15
HIKARI_MAX_AGE_YEARS = 20
HIKARI_MIN_HOUSE_LAND = 150
MIN_HOUSE_LAND = 200
MIN_HOUSE_BUILDING = 100
MIN_CONDO_AREA = 35 / 0.3025  # Exclusive floor area >= 35 tsubo.
PREFERRED_CONDO_AREA = 132.23  # roughly 40 tsubo; preference, not a hard cutoff
PRICE_BASIS = 'sale_price_field_v2'

# Houses keep the large-lot requirements. Condos use exclusive floor area instead,
# so they are never incorrectly rejected for not owning 200 m2 of land.
TARGET_SOURCES = [
    ("肥後大津站周邊", "house", "https://suumo.jp/chukoikkodate/kumamoto/ek_77695/"),
    ("肥後大津站周邊", "house_new", "https://suumo.jp/ikkodate/kumamoto/ek_77695/"),
    ("菊陽町", "house", "https://suumo.jp/chukoikkodate/kumamoto/sc_kikuchigun/"),
    ("合志市", "house", "https://suumo.jp/chukoikkodate/kumamoto/sc_koshi/"),
    ("光之森中古", "mixed", "https://suumo.jp/b/kodate/kw/%E5%85%89%E3%81%AE%E6%A3%AE%E3%80%80%E4%B8%AD%E5%8F%A4%E7%89%A9%E4%BB%B6/"),
    ("光之森新築", "mixed", "https://suumo.jp/b/kodate/kw/%E5%85%89%E3%81%AE%E6%A3%AE%E3%80%80%E6%96%B0%E7%AF%89/"),
    ("熊本市東區", "house", "https://suumo.jp/chukoikkodate/kumamoto/sc_kumamotoshihigashi/"),
    ("熊本市北區", "house", "https://suumo.jp/chukoikkodate/kumamoto/sc_kumamotoshikita/"),
    ("菊陽町", "house_new", "https://suumo.jp/ikkodate/kumamoto/sc_kikuchigun/"),
    ("合志市", "house_new", "https://suumo.jp/ikkodate/kumamoto/sc_koshi/"),
    ("熊本市東區", "house_new", "https://suumo.jp/ikkodate/kumamoto/sc_kumamotoshihigashi/"),
    ("熊本市北區", "house_new", "https://suumo.jp/ikkodate/kumamoto/sc_kumamotoshikita/"),
    ("熊本市中央區", "house", "https://suumo.jp/chukoikkodate/kumamoto/sc_kumamotoshichuo/"),
    ("熊本市中央區", "house_new", "https://suumo.jp/ikkodate/kumamoto/sc_kumamotoshichuo/"),
    ("熊本市中央區", "condo", "https://suumo.jp/ms/chuko/kumamoto/sc_kumamotoshichuo/"),
    ("熊本市東區", "condo", "https://suumo.jp/ms/chuko/kumamoto/sc_kumamotoshihigashi/"),
    ("熊本市北區", "condo", "https://suumo.jp/ms/chuko/kumamoto/sc_kumamotoshikita/"),
    ("熊本市新築大樓", "condo_new", "https://suumo.jp/ms/shinchiku/kumamoto/"),
]
CONDO_REGIONS = {"熊本市中央區", "熊本市東區", "熊本市北區", "光之森"}
HOUSE_REGIONS = {"大津町", "熊本市中央區", "菊陽町", "光之森", "光之森周邊", "合志市", "熊本市東區", "熊本市北區"}


def is_hikari(address):
    """The 光の森 neighbourhood, not a station name in an unrelated address."""
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", address or ""))
    return bool(re.search(r"菊陽町光の森(?:[1-7](?:丁目)?|$)", compact))


def parse_price(value):
    """Read the first advertised price, including 億; 0 means unknown."""
    value = unicodedata.normalize("NFKC", value).replace(",", "")
    m = re.search(r"(\d+(?:\.\d+)?)億(?:(\d+(?:\.\d+)?)万)?円|(\d+(?:\.\d+)?)万円", value)
    if not m:
        return 0
    return round(float(m[1]) * 100000000 + float(m[2] or 0) * 10000) if m[1] else round(float(m[3]) * 10000)


def sale_field(soup, names):
    for heading in soup.find_all(['th', 'dt']):
        label = re.sub(r'\s+', '', heading.get_text())
        if not any(label.startswith(name) for name in names):
            continue
        cell = heading.find_next_sibling(['td', 'dd'])
        if cell:
            return cell.get_text(' ', strip=True)
    return ''


def advertised_price(soup):
    # Titles can contain gift amounts and monthly loan payments. Never parse them as sale prices.
    value = sale_field(soup, ['販売価格', '物件価格', '価格'])
    if not value:
        # SUUMO mobile exposes an explicit price component without a visible label.
        mobile_price = soup.select_one('.basic-info-list__item__text--kakaku')
        value = mobile_price.get_text(' ', strip=True) if mobile_price else ''
    if not value:
        text = normalize_text(soup)
        found = re.search(r'(?:^|\s)(?:販売価格|物件価格|価格)\s+([^\n]{1,180})', text)
        value = found[1] if found else ''
        value = re.split(r'所在地|間取り|専有面積|土地面積|月々|住宅ローン', value)[0]
    if re.match(r'\s*(?:価格\s*)?未定', value):
        return 0
    price = parse_price(value)
    if not price:
        raise ValueError('Sale-price field missing or unreadable; refusing title/monthly-payment fallback')
    return price


def init_db():
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute(
        """CREATE TABLE IF NOT EXISTS properties(
        property_id TEXT PRIMARY KEY,title TEXT,url TEXT,region TEXT,address TEXT,
        current_price INTEGER,land_area REAL,building_area REAL,layout TEXT,
        build_year TEXT,first_seen_date TEXT,last_seen_date TEXT,
        status TEXT DEFAULT 'active',property_type TEXT DEFAULT 'house')"""
    )
    columns = {row[1] for row in cur.execute("PRAGMA table_info(properties)")}
    if "property_type" not in columns:
        cur.execute("ALTER TABLE properties ADD COLUMN property_type TEXT DEFAULT 'house'")
    if "price_basis" not in columns:
        cur.execute("ALTER TABLE properties ADD COLUMN price_basis TEXT DEFAULT 'legacy_unverified'")
    if "amenities_json" not in columns:
        cur.execute("ALTER TABLE properties ADD COLUMN amenities_json TEXT DEFAULT '{}'")
    cur.execute(
        """CREATE TABLE IF NOT EXISTS price_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT,property_id TEXT,price INTEGER,
        recorded_at TEXT,FOREIGN KEY(property_id) REFERENCES properties(property_id))"""
    )
    history_columns = {row[1] for row in cur.execute('PRAGMA table_info(price_history)')}
    for name, default in [('evidence_version', 'legacy_unverified'), ('event_type', 'unverified')]:
        if name not in history_columns:
            cur.execute(f"ALTER TABLE price_history ADD COLUMN {name} TEXT DEFAULT '{default}'")
    conn.commit()
    conn.close()


def normalize_text(soup):
    return (
        " ".join(soup.stripped_strings)
        .replace("ｍ²", "m2")
        .replace("m²", "m2")
        .replace("㎡", "m2")
        .replace("平米", "m2")
    )


def first_number(patterns, text):
    for pattern in patterns:
        match = re.search(pattern, text, re.S)
        if match:
            return float(match.group(1).replace(",", ""))
    return 0.0


def field_area(soup, label, largest=False):
    """Read only the labelled square-metre field, including split HTML units."""
    value = re.sub(r'\s+', '', unicodedata.normalize('NFKC', sale_field(soup, [label])))
    value = value.replace('㎡', 'm2').replace('平米', 'm2')
    match = re.match(r'([\d,]+(?:\.\d+)?)(?:m2)?[~～〜-]([\d,]+(?:\.\d+)?)m2', value)
    if match:
        values = [float(v.replace(',', '')) for v in match.groups()]
        return max(values) if largest else min(values)
    match = re.match(r'([\d,]+(?:\.\d+)?)m2', value)
    return float(match.group(1).replace(',', '')) if match else 0.0


def parse_region(address, title, fallback):
    if is_hikari(address):
        return "光之森"
    joined = address
    if "熊本市東区" in joined:
        return "熊本市東區"
    if "熊本市北区" in joined:
        return "熊本市北區"
    if "熊本市中央区" in joined:
        return "熊本市中央區"
    if "熊本市南区" in joined:
        return "熊本市南區"
    if "熊本市西区" in joined:
        return "熊本市西區"
    if "大津町" in joined:
        return "大津町"
    if "菊陽" in joined:
        return "菊陽町"
    if "合志" in joined:
        return "合志市"
    return fallback


def build_date(text, is_new=False):
    patterns = [
        r"(?:完成時期|完成予定時期?)\s*(?:\(築年月\)\s*)?((?:19|20)\d{2}年\d{1,2}月)",
        r"築年月\s*((?:19|20)\d{2}年\d{1,2}月)",
    ]
    if is_new:
        patterns.append(r"引渡可能時期\s*((?:20)\d{2}年\d{1,2}月)")
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return ""


def within_age_limit(date_text, strict=False, now=None):
    match = re.match(r"(\d{4})年(\d{1,2})月", date_text)
    if not match:
        return False
    built_month = int(match.group(1)) * 12 + int(match.group(2))
    now = now or datetime.now(ZoneInfo('Asia/Tokyo'))
    if not 1 <= int(match.group(2)) <= 12:
        return False
    age_years = HIKARI_MAX_AGE_YEARS if strict else MAX_AGE_YEARS
    cutoff_month = (now.year - age_years) * 12 + now.month
    return built_month >= cutoff_month


def detail(pid, href, label, property_type):
    from extra_sources import valid_detail_url
    url = urljoin("https://suumo.jp", href.split("?")[0])
    if not valid_detail_url('suumo_' + pid, url):
        raise ValueError('Unapproved detail URL')
    response = requests.get(url, headers=HEADERS, timeout=25)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    text = normalize_text(soup)
    if not valid_detail_url('suumo_' + pid, response.url):
        raise ValueError("detail identity mismatch")

    early_text = text[:2500]
    is_house = property_type in {"house", "house_new"}
    is_new = property_type in {"house_new", "condo_new"}
    price = advertised_price(soup)
    land = field_area(soup, '土地面積', largest=is_new)
    area = field_area(soup, '建物面積' if is_house else '専有面積', largest=is_new)

    layout_match = re.search(r"(\d+LDK(?:\+S（納戸）)?(?:\s*[～~-]\s*\d+LDK)?|\d+DK)", text)
    date_field = sale_field(soup, ['完成時期', '完成予定時期', '築年月'])
    compact_date = re.sub(r'\s+', '', unicodedata.normalize('NFKC', date_field))
    date_match = re.search(r'(?:19|20)\d{2}年\d{1,2}月', compact_date)
    completed = date_match.group(0) if date_match else build_date(text, is_new=is_new)
    address_match = re.search(
        r"(熊本県.*?)(?:\s*地図を見る|\s*\[\s*地図\s*\]|\s+TOP\s)", early_text
    )
    if not address_match:
        address_match = re.search(
            r"所在地\s*(熊本県.*?)(?:\s*交通\s|\s*月々支払い|\s*情報提供日)", text
        )
    heading = soup.find("h1")
    title = " ".join(heading.stripped_strings) if heading else (
        soup.title.get_text(" ", strip=True) if soup.title else f"SUUMO {pid}"
    )
    address = sale_field(soup, ['所在地']) or (address_match.group(1).strip() if address_match else '')
    if not address:
        raise ValueError('Property address missing; refusing source-label fallback')
    region = parse_region(address, title, '')

    print(
        f"PARSE {pid}: type={property_type} price={price} land={land} "
        f"area={area} built={completed} region={region} url={url}"
    )
    hikari = is_hikari(address)
    if not completed or not within_age_limit(completed, strict=hikari):
        return None

    if hikari:
        # Hikari houses require verified land >=150 m2; other area exemptions remain.
        matches = land >= HIKARI_MIN_HOUSE_LAND if is_house else area >= MIN_CONDO_AREA
    elif is_house:
        matches = (
            region in HOUSE_REGIONS
            and 0 < price <= MAX_PRICE
            and land >= MIN_HOUSE_LAND
            and area >= MIN_HOUSE_BUILDING
        )
    else:
        known_price_matches = price > 0  # Condos have no purchase-price ceiling.
        price_pending_new_build = property_type == "condo_new" and price == 0
        matches = (
            region in CONDO_REGIONS
            and area >= MIN_CONDO_AREA
            and (known_price_matches or price_pending_new_build)
        )
    if not matches:
        return None

    return {
        "property_id": "suumo_" + pid,
        "photo_urls": extract_photos(response.text, url),
        "title": title,
        "url": url,
        "region": region,
        "address": address,
        "current_price": price,
        "land_area": land,
        "building_area": area,
        "layout": layout_match.group(1) if layout_match else "",
        "build_year": completed,
        "property_type": property_type,
        "price_basis": PRICE_BASIS,
        "amenities_json": json.dumps(extract_amenities(soup, address, url), ensure_ascii=False),
    }


def hikari_listing_page(html, page_url, root_url):
    """Return same-search pagination and residential detail links with relevant addresses."""
    soup = BeautifulSoup(html, "html.parser")
    root_path = unquote(urlparse(root_url).path).rstrip("/") + "/"
    pages, pairs = set(), {}
    for a in soup.select("a[href]"):
        href = urljoin(page_url, a["href"]).split("?")[0]
        parsed = urlparse(href)
        if parsed.scheme != "https" or parsed.hostname != "suumo.jp":
            continue
        path = unquote(parsed.path)
        if re.fullmatch(re.escape(root_path) + r"\d+/", path):
            pages.add(href)
        m = re.fullmatch(r"/(chukoikkodate|ikkodate|ms/chuko|ms/shinchiku)/kumamoto/[^/]+/nc_(\d+)/?", parsed.path)
        if not m:
            continue
        card = a.find_parent("div", class_="cassette")
        address = None
        listed_date = ""
        if card:
            for header in card.select(".cassette_item-header"):
                value = header.find_next_sibling(class_="cassette_item-body")
                if not value:
                    continue
                name = header.get_text(strip=True)
                if name == "所在地":
                    address = value.get_text("", strip=True)
                elif name in {"築年月", "完成時期", "完成予定時期"}:
                    listed_date = value.get_text("", strip=True)
        # Missing card address still gets a detail-page check; never trust title/station alone.
        if address and not is_hikari(address):
            continue
        kind = {"chukoikkodate": "house", "ikkodate": "house_new",
                "ms/chuko": "condo", "ms/shinchiku": "condo_new"}[m[1]]
        pairs[m[2]] = (href, kind, listed_date)
    return pairs, pages


def scrape_hikari(url, report=None):
    pending, visited, pairs = {url}, set(), {}
    while pending and len(visited) < 100:
        page_url = sorted(pending)[0]
        pending.remove(page_url)
        if page_url in visited:
            continue
        visited.add(page_url)
        try:
            for attempt in range(2):
                try:
                    response = requests.get(page_url, headers=HEADERS, timeout=25)
                    response.raise_for_status()
                    break
                except requests.RequestException as exc:
                    status = exc.response.status_code if exc.response is not None else 0
                    if attempt or (status and status < 500):
                        raise
                    time.sleep(1)
            found, pages = hikari_listing_page(response.text, page_url, url)
            pairs.update(found)
            pending.update(pages - visited)
        except requests.RequestException as exc:
            if report is not None:
                report["errors"] += 1
            print(f"WARN Hikari list page {page_url}: {exc}")
    if report is not None:
        report["scope"] = f"光之森地址核對；列表分頁 {len(visited)} 頁；屋齡20年內；一戶建土地至少150㎡；價格及建物面積沿用光之森例外"
        report["discovered"] = len(pairs)
        if pending:
            report["errors"] += 1
            report["scope"] += "；分頁達保護上限，未完整"
    items = []
    for pid, (href, kind, listed_date) in sorted(pairs.items()):
        if re.match(r"\d{4}年\d{1,2}月", listed_date) and not within_age_limit(listed_date, strict=True):
            continue
        try:
            item = detail(pid, href, "光之森", kind)
            if item and is_hikari(item["address"]):
                items.append(item)
        except Exception as exc:
            if report is not None:
                report["errors"] += 1
            print(f"WARN Hikari detail {pid}: {exc}")
    return items


def scrape(label, property_type, url, report=None):
    if property_type == "mixed":
        return scrape_hikari(url, report)
    listing_headers = HEADERS.copy()
    if property_type in {"house_new", "condo_new"}:
        # SUUMO's mobile new-build listings can omit canonical /nc_ detail links.
        listing_headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/140.0 Safari/537.36"
        )
    response = requests.get(url, headers=listing_headers, timeout=25)
    response.raise_for_status()
    pairs = []
    seen = set()
    for match in re.finditer(r'href=["\']([^"\']*/nc_(\d+)/?[^"\']*)["\']', response.text):
        href, pid = match.group(1), match.group(2)
        if pid not in seen:
            seen.add(pid)
            pairs.append((pid, href))
    if report is not None:
        report["discovered"] = len(pairs)
    print(f"DISCOVER {label}/{property_type}: {len(pairs)} detail links")
    items = []
    for pid, href in pairs:
        try:
            item = detail(pid, href, label, property_type)
            if item:
                items.append(item)
        except Exception as exc:
            if report is not None:
                report["errors"] += 1
            print(f"WARN detail {pid}: {exc}")
    return items


def save(items, report=None):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    today = datetime.now(ZoneInfo('Asia/Tokyo')).strftime("%Y-%m-%d")
    cur.execute('CREATE TABLE IF NOT EXISTS run_report(id INTEGER PRIMARY KEY, payload TEXT)')
    previous_row = cur.execute('SELECT payload FROM run_report WHERE id=1').fetchone()
    previous = json.loads(previous_row[0]) if previous_row else {}
    unique, photo_report = deduplicate(items, previous.get('photo_dedup', {}))
    duplicate_ids = {x['property_id'] for x in photo_report['duplicates']}
    unique_ids = {x['property_id'] for x in unique}
    ids = {item["property_id"] for item in items}
    new = changed = 0
    new_ids = []
    listing_changes = []
    for item in items:
        old = cur.execute(
            "SELECT current_price,price_basis,status,title,address,region,land_area,building_area,layout,build_year,property_type,url FROM properties WHERE property_id=?", (item["property_id"],)
        ).fetchone()
        updates = []
        if old is None:
            updates.append('首次收錄（非確認剛上市）')
        else:
            a,b=old[0],item['current_price']
            if old[1] == item['price_basis']:
                if a and b and a != b:
                    updates.append(f'{"降價" if b<a else "調高"}：{a/10000:,.2f}→{b/10000:,.2f}萬円')
                elif not a and b:
                    updates.append(f'新確認售價：{b/10000:,.2f}萬円')
            elif a != b:
                updates.append('價格口徑重新核對，不視為漲跌')
            if old[2] != 'active':
                updates.append('再次讀到刊登')
            for i,k,label in [(3,'title','標題'),(4,'address','地址'),(5,'region','區域'),(6,'land_area','土地㎡'),(7,'building_area','建物㎡'),(8,'layout','格局'),(9,'build_year','完工年月'),(10,'property_type','類型')]:
                before,after=old[i],item.get(k)
                if after and '待確認' not in str(after) and after != before:
                    updates.append(f'{label}：{before or "待核"}→{after}')
        if updates:
            listing_changes.append(dict(property_id=item['property_id'],title=item['title'],region=item['region'],url=item['url'],updates=updates))
        if old is None:
            new_ids.append(item["property_id"])
            new += 1
            cur.execute(
                """INSERT INTO properties(
                property_id,title,url,region,address,current_price,land_area,
                building_area,layout,build_year,first_seen_date,last_seen_date,
                status,property_type,price_basis,amenities_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'active',?,?,?)""",
                (
                    item["property_id"], item["title"], item["url"], item["region"],
                    item["address"], item["current_price"], item["land_area"],
                    item["building_area"], item["layout"], item["build_year"],
                    today, today, item["property_type"], item['price_basis'], item.get("amenities_json", "{}"),
                ),
            )
            cur.execute(
                "INSERT INTO price_history(property_id,price,recorded_at,evidence_version,event_type) VALUES(?,?,?,?,?)",
                (item["property_id"], item["current_price"], today, item['price_basis'], 'initial'),
            )
        else:
            if old[0] != item["current_price"] or old[1] != item['price_basis']:
                event_type = 'rebaseline' if old[1] != item['price_basis'] else ('price_change' if old[0] and item['current_price'] else 'price_announced')
                changed += int(event_type == 'price_change')
                cur.execute(
                    "INSERT INTO price_history(property_id,price,recorded_at,evidence_version,event_type) VALUES(?,?,?,?,?)",
                    (item["property_id"], item["current_price"], today, item['price_basis'], event_type),
                )
            cur.execute(
                """UPDATE properties SET title=?,url=?,region=?,address=?,current_price=?,
                land_area=?,building_area=?,layout=?,build_year=?,last_seen_date=?,
                property_type=?,price_basis=?,amenities_json=?,status='active' WHERE property_id=?""",
                (
                    item["title"], item["url"], item["region"], item["address"],
                    item["current_price"], item["land_area"], item["building_area"],
                    item["layout"], item["build_year"], today, item["property_type"],
                    item['price_basis'], item.get('amenities_json', '{}'), item["property_id"],
                ),
            )
    for pid, status, title, region, url in cur.execute(
        "SELECT property_id,status,title,region,url FROM properties"
    ).fetchall():
        if pid not in ids:
            if status=='active' and items:
                listing_changes.append(dict(property_id=pid,title=title,region=region,url=url,
                    updates=['本輪未讀到（範圍及來源有限，並非確認下架或成交）']))
            cur.execute("UPDATE properties SET status='unverified' WHERE property_id=?", (pid,))
    for pid in duplicate_ids:
        cur.execute("UPDATE properties SET status='duplicate' WHERE property_id=?", (pid,))
    if report is not None:
        report['photo_dedup'] = photo_report
        report['property_ids'] = sorted(unique_ids)
        report['count'] = len(unique)
        report['new_property_ids'] = sorted(set(new_ids) - duplicate_ids)
        report['listing_changes'] = [x for x in listing_changes if x['property_id'] not in duplicate_ids]
        cur.execute('CREATE TABLE IF NOT EXISTS run_report(id INTEGER PRIMARY KEY, payload TEXT)')
        cur.execute('INSERT OR REPLACE INTO run_report VALUES(1,?)', (json.dumps(report, ensure_ascii=False),))
    conn.commit()
    conn.close()
    print(f"OK verified_inventory={len(items)} new={new} price_changes={changed}")


if __name__ == "__main__":
    from extra_sources import collect
    init_db()
    inventory, statuses = [], []
    seen_ids = set()
    for source_label, source_type, source_url in TARGET_SOURCES:
        report = dict(source="SUUMO / " + source_label + "/" + source_type,
                      scope="列表首頁", discovered=0, matched=0, errors=0, unreadable=0)
        try:
            found = scrape(source_label, source_type, source_url, report)
            report["matched"] = len(found)
            report["status"] = ("部分完成" if report["discovered"] else "連線或解析失敗") if report["errors"] else ("完成" if report["discovered"] else "未辨識到詳細頁；待檢查")
            for item in found:
                if item["property_id"] not in seen_ids:
                    seen_ids.add(item["property_id"])
                    inventory.append(item)
        except Exception as exc:
            report["status"] = "連線或解析失敗"
            report["errors"] += 1
            print(f"WARN source {source_label}/{source_type}: {exc}")
        statuses.append(report)
    extra, reports = collect(sys.modules[__name__])
    for item in extra:
        if item["property_id"] not in seen_ids:
            inventory.append(item)
            seen_ids.add(item["property_id"])
    statuses.extend(reports)
    # Persist every source outcome, including failed/empty runs. Notifications use
    # this exact run's IDs, never yesterday's or an earlier same-day inventory.
    payload = dict(checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   sources=statuses, property_ids=sorted(seen_ids), count=len(inventory), price_parser_version=PRICE_BASIS)
    from sekisui_source import collect as collect_sekisui
    payload.update(collect_sekisui(sys.modules[__name__]))
    save(inventory, payload)
    print("RUN_REPORT " + json.dumps(payload, ensure_ascii=False), flush=True)


