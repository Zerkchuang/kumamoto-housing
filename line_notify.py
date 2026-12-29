import json
import sys
import os
import sqlite3
import hmac
import hashlib
import time
import uuid
from urllib.parse import urlparse
import requests
from extra_sources import valid_detail_url
from inventory import load_inventory
from amenities import amenity_text
from mirai_source import pending_blocks
from sekisui_source import builder_blocks

DB_NAME = 'kumamoto_properties.db'


def load_report():
    return load_inventory(DB_NAME)[1]


def get_matching_properties(report):
    rows, current = load_inventory(DB_NAME)
    if current != report:
        raise RuntimeError('Inventory changed during notification; retry with current report')
    for row in rows:
        if not valid_detail_url(row['property_id'], row['url']):
            raise RuntimeError('Unverified detail URL: ' + row['property_id'])
    return sorted(rows, key=lambda r: (
        0 if r['property_type'] not in {'house', 'house_new'} and r['building_area'] >= 132.23 else 1,
        r['region'], r['property_type'], r['current_price']))


def tax_budget(price):
    if not price:
        return '稅金粗估：價格未定，待取得售價與課稅評價額'
    return (f'稅金預留：購入後一次性約{round(price*.005/10000)}–{round(price*.03/10000)}萬円；'
            f'每年約{round(price*.003/10000)}–{round(price*.012/10000)}萬円')


def build_messages(report, rows):
    # A single concise update; missing fields have no labels or placeholders.
    rows = sorted(rows, key=lambda r: (r['region'] != '光之森', r['region'], r['current_price']))
    header = f"🏡 熊本房源｜{report['checked_at']}\n刊登 {len(rows)} 筆（跨站可能重複）；可售狀態以仲介回覆為準。"
    updates=report.get('listing_changes', [])
    change_blocks=[f'物件變動 {len(updates)} 筆（刊登非獨立房屋數）']
    for c in updates:
        change_blocks.append(f"【{c['region']}】{c['title'][:65]}\n"+'；'.join(c['updates'])+'\n'+c['url'])
    blocks = []
    for r in rows:
        marker = '🔴 新增｜' if r['property_id'] in report.get('new_property_ids', []) else ''
        title = f"{marker}【{r['region']}】{r['title'][:65]}"
        facts = []
        if r.get('current_price'):
            facts.append(f"{r['current_price']/10000:,.0f}萬円")
        if r['property_type'] in {'house', 'house_new'} and r.get('land_area'):
            facts.append(f"土地{r['land_area']:g}㎡")
        if r.get('building_area'):
            facts.append(f"建物{r['building_area']:g}㎡")
        for key in ('layout', 'build_year'):
            if r.get(key) and '待確認' not in str(r[key]):
                facts.append(str(r[key]))
        base = '\n'.join([title, '｜'.join(facts), r['url']])
        for evidence_row in report.get('photo_dedup', {}).get('photo_records', []):
            if evidence_row.get('url') == r['url']:
                base += ''.join('\n其他刊登：'+x['url'] for x in evidence_row.get('alternate_listings',[]))
                break
        nearby = amenity_text(r)
        blocks.append(base + ('\n' + nearby if nearby else ''))
    evidence = report.get('photo_dedup', {})
    header += f"\n照片去重：移除 {evidence.get('removed_count',0)} 筆重複；{evidence.get('unverified_count',0)} 筆缺照片證據，保留待查。"
    # Preserve every changed listing and link; split instead of failing on a long report.
    if not rows:
        header += '\n本輪沒有取得符合刊登；不等於市場無房或已售。'
    parts=[header]+change_blocks+blocks
    chunks,current=[], ''
    for block in parts:
        # Long property text is safely split, no silent truncation.
        for i in range(0,len(block),4500):
            fragment=block[i:i+4500]
            if current and len(current)+len(fragment)+2>4500:
                chunks.append(current);current=''
            current+=('\n\n' if current else '')+fragment
    if current:chunks.append(current)
    return chunks


KUMAMOTO_REPORT_URL = 'https://kumamoto-home-map.chuangkaifu.chatgpt.site/updates.html'


def summarize_housing(report, rows):
    changes=report.get('listing_changes', [])
    lines=[f"🏡 熊本房源更新｜{report['checked_at']}", f"刊登 {len(rows)} 筆｜物件變動 {len(changes)} 筆"]
    for c in changes[:5]:
        lines.append(f"【{c.get('region','')}】{c['title'][:40]}："+'；'.join(c['updates'])[:180])
    if len(changes)>5:
        lines.append(f"其餘 {len(changes)-5} 筆變動詳見網站。")
    lines.extend(['完整物件清單、變動前後及原始連結：',KUMAMOTO_REPORT_URL,'未再讀到不等於已售；來源範圍與時間以報告為準。'])
    return ['\n'.join(lines)]


def resolve_target(token):
    endpoint = os.getenv('LINE_PUSH_TARGET_URL')
    if endpoint:
        signature = hmac.new(token.encode(), b'get-push-target', hashlib.sha256).hexdigest()
        for attempt in range(3):
            try:
                response = requests.get(endpoint, headers={'X-Push-Signature': signature}, timeout=60)
                response.raise_for_status()
                break
            except requests.RequestException as exc:
                if attempt == 2:
                    raise
                code = exc.response.status_code if exc.response is not None else 0
                if code == 429:
                    try: delay = max(30 * (2**attempt), int(exc.response.headers.get('Retry-After','0')))
                    except ValueError: delay = 30 * (2**attempt)
                    if delay > 180:
                        raise RuntimeError('房產推播目標服務限流，等待時間超過本次重試上限') from exc
                    time.sleep(delay)
                elif code and code < 500:
                    raise
                else:
                    time.sleep(10 * (attempt + 1))
        target = response.json().get('target')
        if not target:
            raise RuntimeError('Render returned no LINE push target')
        return target
    return os.getenv('LINE_USER_ID')


def push_line(messages):
    token = os.getenv('LINE_CHANNEL_ACCESS_TOKEN')
    if not token:
        raise RuntimeError('LINE channel access token not configured')
    target = resolve_target(token)
    if not target:
        raise RuntimeError('LINE push target not configured')
    # Five messages per API call; never silently truncate the remaining results.
    for start in range(0, len(messages), 5):
        payload = {'to': target, 'messages': [{'type': 'text', 'text': part} for part in messages[start:start+5]]}
        retry_key = str(uuid.uuid4())
        for attempt in range(3):
            try:
                r = requests.post('https://api.line.me/v2/bot/message/push',
                    headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json',
                             'X-Line-Retry-Key': retry_key}, json=payload, timeout=20)
                if r.status_code == 409 and r.headers.get('x-line-accepted-request-id'):
                    break
                r.raise_for_status()
                break
            except requests.RequestException as exc:
                code = exc.response.status_code if exc.response is not None else 0
                if attempt == 2 or (code and code < 500):
                    raise
                time.sleep(2 ** attempt)
        print(f'LINE batch {start//5+1} accepted: HTTP {r.status_code}')
    print(f'LINE notification sent successfully: {len(messages)} message chunks')


if __name__ == '__main__':
    report = load_report()
    rows = get_matching_properties(report)
    messages = build_messages(report, rows)
    if os.getenv('LINE_DRY_RUN') == '1':
        print('\n\n--- MESSAGE ---\n\n'.join(messages))
    elif '--summary' in sys.argv:
        from pathlib import Path
        expected='\n\n--- MESSAGE ---\n\n'.join(messages)+'\n'
        if Path('kumamoto_preview.txt').read_text()!=expected:
            raise RuntimeError('網站報告與本輪房源不一致，停止發送摘要')
        push_line(summarize_housing(report, rows))
    else:
        push_line(messages+[KUMAMOTO_REPORT_URL])



