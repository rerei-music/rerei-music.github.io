"""Refresh the artist's published singles without deleting any existing entries."""
import argparse
import datetime as dt
import html
import json
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ARTIST = 6784674311
LOOKUP = f'https://itunes.apple.com/lookup?id={ARTIST}&entity=album&limit=200&country=jp'
PATH = Path('index.html')


def key(s):
    return unicodedata.normalize('NFKC', s).strip().casefold()


def js(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).replace('<', '\u003c').replace('>', '\u003e').replace('&', '\u0026').replace('\u2028', '\u2028').replace('\u2029', '\u2029')


def parse(source, pattern):
    matches = list(re.finditer(pattern, source, re.S))
    if len(matches) != 1:
        raise ValueError(f'Expected one source block, found {len(matches)}: {pattern}')
    return json.loads(matches[0].group(1))


def replace(source, pattern, value):
    result, count = re.subn(pattern, lambda m: m.group(1) + value + m.group(3), source, flags=re.S)
    if count != 1:
        raise ValueError(f'Expected one replacement, found {count}')
    return result


def fetch():
    req = Request(LOOKUP, headers={'User-Agent': 'RereiCatalogSync/1.0', 'Accept': 'application/json'})
    with urlopen(req, timeout=25) as response:
        return json.load(response)


def valid_rows(data, now):
    results = data.get('results', [])
    if not any(r.get('wrapperType') == 'artist' and r.get('artistId') == ARTIST for r in results):
        raise ValueError('Artist identity was not confirmed by Apple')
    rows = {}
    for r in results:
        if r.get('wrapperType') != 'collection' or r.get('artistId') != ARTIST or r.get('country') != 'JPN' or r.get('trackCount') != 1:
            continue
        name = r.get('collectionName', '')
        if not name.endswith(' - Single'):
            continue
        title = name[:-len(' - Single')].strip()
        if not title or len(title) > 140 or title in ('__proto__', 'constructor', 'prototype', 'toString') or any(ord(c) < 32 for c in title):
            continue
        cid = r.get('collectionId')
        if not isinstance(cid, int) or cid <= 0:
            continue
        uri = urlsplit(r.get('collectionViewUrl', ''))
        if uri.scheme != 'https' or uri.hostname != 'music.apple.com' or not uri.path.startswith('/jp/album/') or not uri.path.endswith('/' + str(cid)):
            continue
        try:
            released = dt.datetime.fromisoformat(r['releaseDate'].replace('Z', '+00:00'))
        except (KeyError, TypeError, ValueError):
            continue
        if released > now:
            continue
        art = r.get('artworkUrl100', '')
        a = urlsplit(art)
        if a.scheme != 'https' or not (a.hostname or '').endswith('.mzstatic.com'):
            art = 'rerei-logo-2026.jpeg'
        else:
            art = re.sub(r'/100x100bb\.jpg$', '/600x600bb.jpg', art)
        candidate = {'title': title, 'id': cid, 'url': f'https://music.apple.com/jp/album/{cid}', 'date': released, 'art': art}
        k = key(title)
        if k in rows and rows[k]['id'] != cid:
            raise ValueError(f'Ambiguous same-title releases: {title}. No changes made.')
        rows[k] = candidate
    if len(rows) < 3:
        raise ValueError('Apple returned too few matching releases; no changes made')
    return rows


def latest_card(row, i):
    title, url, art = (html.escape(str(row[x]), quote=True) for x in ('title', 'url', 'art'))
    year = row['date'].year
    return f'<article class="latest-card"><a href="{url}" target="_blank" rel="noopener" class="latest-art"><img src="{art}" alt="{title} ジャケット" loading="lazy" width="316" height="316"><span class="latest-index">{i:02d}</span></a><div class="latest-info"><div><span class="eyebrow">SINGLE / {year}</span><h3>{title}</h3></div><a class="listen-cta" href="{url}" target="_blank" rel="noopener" aria-label="{title}をApple Musicで聴く">聴く ↗</a></div></article>'


def sync(source, data, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = valid_rows(data, now)
    songs = parse(source, r'const SONGS = (\[.*?\]);')
    apple = parse(source, r'const APPLE_ALBUMS = (\{.*?\});')
    latest = parse(source, r'const LATEST_TITLES = new Set\((\[.*?\])\);')
    seen = {key(title): title for title, _ in songs}
    if len(seen) != len(songs):
        raise ValueError('Existing catalog has ambiguous titles; refusing to overwrite it')
    additions = []
    link_count = 0
    ids = {url.rsplit('/', 1)[-1] for url in apple.values()}
    for k, row in sorted(rows.items(), key=lambda x: (x[1]['date'], x[1]['id']), reverse=True):
        if k in seen:
            title = seen[k]
            if title not in apple and str(row['id']) not in ids:
                apple[title] = row['url']
                ids.add(str(row['id']))
                link_count += 1
            continue
        if str(row['id']) in ids:
            continue
        idx = next((i for i, (title, _) in enumerate(songs) if key(title) in rows and (rows[key(title)]['date'], rows[key(title)]['id']) < (row['date'], row['id'])), len(songs))
        songs.insert(idx, [row['title'], row['url']])
        apple[row['title']] = row['url']
        seen[k] = row['title']
        ids.add(str(row['id']))
        additions.append(row['title'])
    if additions:
        source = replace(source, r'(const SONGS = )(\[.*?\])(\s*;)', '[\n' + ',\n'.join(js(row) for row in songs) + '\n]')
    # Keep latest cards unchanged during incomplete responses; recover on a future successful check.
    if all(key(title) in rows for title in latest):
        top = sorted(rows.values(), key=lambda r:(r['date'],r['id']), reverse=True)[:3]
        new_titles = [seen[key(row['title'])] for row in top]
        if new_titles != latest:
            source = replace(source, r'(const LATEST_TITLES = new Set\()(\[.*?\])(\);)', js(new_titles))
            source = replace(source, r'(<div class="latest-grid">)(.*?)(</article></div>)', ''.join(latest_card(row,i) for i,row in enumerate(top,1))[:-len('</article>')])
    if additions or link_count:
        source = replace(source, r'(const APPLE_ALBUMS = )(\{.*?\})(\s*;)', js(apple))
    return source, additions, link_count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--fixture')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    data = json.loads(Path(args.fixture).read_text()) if args.fixture else fetch()
    source = PATH.read_text(encoding='utf-8')
    updated, titles, links = sync(source, data)
    print(f'Apple artist {ARTIST}: {len(titles)} new singles; {links} additional verified Apple links')
    for t in titles:
        print('New:', t)
    if updated != source and not args.dry_run:
        PATH.write_text(updated, encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
