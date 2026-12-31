#!/usr/bin/env python3
"""Collect a new State of the State address, sentence by sentence, for the site and the coding sheet.

    python pipeline/fetch_speech.py             collect every [[sots.new]] address in config.toml not collected yet
    python pipeline/fetch_speech.py --dry-run   print the sentences, change nothing

Each [[sots.new]] entry names the year, the governor and one or more pages that print the full text; the first page that
gives a whole speech is used. The text is split into sentences and saved to `[sots] new_file` (in Dropbox) with ids like
2026001: the year, then the sentence's place in the speech. An address is collected once: later runs leave the file
alone, so corrections made in it stay. To collect one again, delete its rows from the file.

The site shows an uncoded address in full, marked as not yet coded. Coders code it in the coding sheet (coding_sheet.py).
"""
import argparse, csv, os, re, sys, tomllib
from html.parser import HTMLParser
from pathlib import Path

import webget
from fetch_reports import UA, allowed

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get('IL_AGENDAS_DATA') or ROOT).expanduser().resolve()
COLS = ['id', 'governor', 'year', 'text', 'source']
WORDS = 2000   # a page with fewer words than this between greeting and farewell isn't the whole speech


class Paragraphs(HTMLParser):
    """The text of each <p> on a page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.open, self.skip = [], False, 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.skip += 1
        elif tag == 'p':
            self.out.append('')
            self.open = True
        elif tag == 'br' and self.open:
            self.out.append('')

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.skip = max(0, self.skip - 1)
        elif tag == 'p':
            self.open = False

    def handle_data(self, data):
        if self.open and not self.skip:
            self.out[-1] += data


def speech(page):
    """The speech's paragraphs: from the greeting ("Speaker Welch, ...") to the last "Thank you" or "God bless"."""
    p = Paragraphs()
    p.feed(page)
    paras = [t for x in p.out if (t := re.sub(r'\s+', ' ', x).strip())]
    first = next((i for i, x in enumerate(paras) if re.match(r'(Mr\. |Madam )?(Speaker|President|Lieutenant Governor) [A-Z]\w+(,| and )', x)), None)
    last = next((i for i in range(len(paras) - 1, -1, -1) if re.match(r'(Thank you|God bless|May God bless)', paras[i])), None)
    return paras[first:last + 1] if first is not None and last is not None and last > first else []


def sentences(paras):
    """Split at . ! ? (and a closing quote) before a capital, a digit or an opening quote; never across paragraphs."""
    out = []
    for p in paras:
        p = re.sub(r'(?<=[a-z0-9][.!?])(?=[A-Z])', ' ', p)   # pages that lose the space between two sentences
        start = 0
        for m in re.finditer(r'[.!?]+[”"’)]*\s+(?=[“"‘(]?[A-Z0-9$#])', p):
            if re.search(r'\b(Mr|Mrs|Ms|Dr|Gov|Lt|Sen|Rep|Rev|Hon|St|Jr|Sr|No|[A-Z]|U\.S|D\.C)\.$', p[start:m.end()].rstrip()):
                continue
            out.append(p[start:m.end()].strip())
            start = m.end()
        out.append(p[start:].strip())
    return [s for s in out if s]


def collect(new):
    for url in new['urls']:
        try:
            if not allowed(url):
                print(f'  {url}: the site asks collectors not to read this page; trying the next one.')
                continue
            paras = speech(webget.get(url, UA)[0].decode('utf-8', 'replace'))
        except Exception as e:  # noqa: BLE001
            print(f'  {url}: {e}')
            continue
        n = sum(len(p.split()) for p in paras)
        if n < WORDS:
            print(f'  {url}: found only {n:,} words of the speech; trying the next page.')
            continue
        return url, sentences(paras)
    return None, []


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv)
    cfg = tomllib.loads((ROOT / 'config.toml').read_text(encoding='utf-8'))['sots']
    if not cfg.get('new'):
        return 0
    f, rows = DATA / cfg['new_file'], []
    if f.exists():
        with f.open(newline='', encoding='utf-8-sig') as fh:
            rows = list(csv.DictReader(fh))
    have, failed, added = {r['year'] for r in rows}, 0, 0
    for new in cfg['new']:
        if str(new['year']) in have:
            continue
        url, found = collect(new)
        if not found:
            print(f'{new["year"]} address: not collected; no page listed in config.toml gave the full text.')
            failed = 1
            continue
        rows += [{'id': new['year'] * 1000 + i, 'governor': new['governor'], 'year': new['year'], 'text': s, 'source': url} for i, s in enumerate(found, 1)]
        added += len(found)
        print(f'{new["year"]} address: {len(found):,} sentences from {url}.')
        if a.dry_run:
            print('\n'.join(f'{i:4} {s}' for i, s in enumerate(found, 1)))
    if added and not a.dry_run:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix('.tmp')
        with tmp.open('w', newline='', encoding='utf-8') as fh:
            w = csv.DictWriter(fh, fieldnames=COLS, extrasaction='ignore')
            w.writeheader()
            w.writerows(rows)
        tmp.replace(f)
    return failed


if __name__ == '__main__':
    sys.exit(main())
