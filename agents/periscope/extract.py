"""Periscope extraction: location parsing, AI role classification and skill matching (all deterministic, no AI model).
Descriptions are read in memory only; nothing here stores them."""
import json, os, re
from collections import Counter

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
SK = json.load(open(os.path.join(ROOT, 'research/periscope/skills.json')))
RO = json.load(open(os.path.join(ROOT, 'research/periscope/roles.json')))
SKILL = {s['id']: s for s in SK['skills']}
AI_CATS = {'genai', 'found', 'dlfw', 'mlops', 'infra', 'domain'}  # hands-on AI skills; research and governance words are too often boilerplate
FAMS = [(f['id'], re.compile(f['title_rx'], re.I)) for f in RO['families']]
EXCL = re.compile(RO['exclude_title_rx'], re.I)

# ---- skills -----------------------------------------------------------------------------------------------------
_ci, _cs = {}, {}
for s in SK['skills']:
    for a in s['aliases']:
        if a.startswith('='):
            _cs[a[1:]] = s['id']
        else:
            _ci[a.lower()] = s['id']


def _rx(words, flags):
    alt = '|'.join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.compile(r'(?<![A-Za-z0-9])(' + alt + r')(?![A-Za-z0-9])', flags)


RX_CI, RX_CS = _rx(_ci, re.I), _rx(_cs, 0)
EO_SEP = re.compile(r'^\s*(?:,?\s*or|/|\|)\s*$', re.I)


def skills_in(text):
    """Returns (skill ids in order of first mention, either-or pairs of substitutes)."""
    hits = [(m.start(), m.end(), _ci[m.group(1).lower()]) for m in RX_CI.finditer(text)]
    hits += [(m.start(), m.end(), _cs[m.group(1)]) for m in RX_CS.finditer(text)]
    hits.sort()
    ids, pairs = [], set()
    for k, (a, b, sid) in enumerate(hits):
        if sid not in ids:
            ids.append(sid)
        if k + 1 < len(hits):
            a2, b2, sid2 = hits[k + 1]
            if sid2 != sid and SKILL[sid]['fn'] == SKILL[sid2]['fn'] and a2 - b < 8 and EO_SEP.match(text[b:a2]):
                pairs.add(tuple(sorted((sid, sid2))))
    return ids, sorted(pairs)


# ---- unmatched-term watch (candidate new skills) ------------------------------------------------------------------
_unmatched = Counter()
_known = {w.lower() for w in list(_ci) + list(_cs)}
STOP = set('''The This That These Those With Your You Our We Are And For From Will Have Has Who What When Where Why How All Any Can May
Must Should Would Could Experience Strong Ability Work Team Teams Role Job Year Years Including Such Other More Most Their They Them
About Join Help Build Building Develop Developing Design Designing Lead Leading Drive Ensure Support Working Knowledge Skills Bachelor
Master Masters PhD Degree Equal Opportunity Employer Benefits Salary Location Remote Hybrid Office Apply Please Note Learn Senior Junior
Staff Principal Engineer Engineering Manager Product Data Science Scientist Research Software Systems System Services Business Company
Customer Customers Global United States India Arab Emirates Inc LLC Ltd Pvt Limited New York San Francisco Bengaluru Bangalore Hyderabad
Pune Chennai Dubai Abu Dhabi Mumbai Delhi Gurgaon Gurugram Noida Seattle Austin Boston Monday Friday January February March April June
July August September October November December Minimum Preferred Qualifications Responsibilities Requirements Basic About Overview
What Who Why Bonus Plus Nice Great Excellent Good Familiarity Proficiency Proven Hands Deep Solid Excellent Understanding'''.split())
TERM = re.compile(r'\b([A-Z][A-Za-z0-9]*(?:[.+#-][A-Za-z0-9]+)*[A-Za-z0-9+#]|[A-Z]{2,6})\b')


def note_unmatched(text):
    seen = set()
    for m in TERM.finditer(text):
        w = m.group(1)
        if len(w) < 3 or w in STOP or w.lower() in _known:
            continue
        seen.add(w)
    _unmatched.update(seen)


def unmatched_top(n):
    return _unmatched.most_common(n)


# ---- places -----------------------------------------------------------------------------------------------------
# Order (12 Dec 2026, Europe and APAC added): 1) a covered country named outright ("Germany", "UK", "GBR") decides the
# country, and only that country's cities are looked for; 2) a place outside the covered countries ("Toronto, Canada")
# drops the location; 3) a US signal (state name or code, "United States") makes it US; 4) otherwise the first known city.
# So "Cambridge, MA" is Boston, "Cambridge, UK" is Cambridge (UK) and "Dublin, CA" is US.
LOCS = RO['locations']
NONUS = [cc for cc in LOCS if cc != 'US']
_w = lambda a: re.compile(r'(?<![a-z])' + re.escape(a) + r'(?![a-z])')


def _city_rx(cc, inside):
    out = []
    for city, al in LOCS[cc]['cities'].items():
        names = set(al) | ({a.split(',')[0] for a in al} if inside else set())
        for a in sorted(names, key=len, reverse=True):
            out.append((_w(a), city))
    return out


_city_in = {cc: _city_rx(cc, True) for cc in LOCS}                        # once the country is known
_city_any = [(rx, cc, city) for cc in ['US', 'IN', 'AE'] + [c for c in NONUS if c not in ('IN', 'AE')]
             for rx, city in _city_rx(cc, False)]                         # no country named: US metros first
_ctry = [(re.compile(r'(?<![a-z])(' + '|'.join(re.escape(a) for a in sorted(LOCS[cc]['aliases'], key=len, reverse=True)) + r')(?![a-z])'), cc)
         for cc in NONUS]
_iso3 = re.compile(r'(?<![A-Za-z])(' + '|'.join(LOCS[cc]['iso3'] for cc in NONUS) + r')(?![A-Za-z])')
_iso3cc = {LOCS[cc]['iso3']: cc for cc in NONUS}
_outside = re.compile(r'(?<![a-z])(' + '|'.join(re.escape(a) for a in RO.get('outside', [])) + r')(?![a-z])')
_ctry_us = re.compile(r'(?<![a-z])(united states|usa|u\.s\.a?\.?|united states of america)(?![a-z])')
_states = re.compile(r'(?<![a-z])(' + '|'.join(LOCS['US']['states']) + r')(?![a-z])')
_codes = re.compile(r'(?:,\s*|\bUS[-, ]+)(' + '|'.join(c for c in LOCS['US']['state_codes'] if c != 'IN') + r')\b')
_us_tok = re.compile(r'(^|[\s,(-])US($|[\s,)-])')


def _named_country(s, low):
    """The covered non-US country a location names outright, or None. When several are named, the last one wins
    (countries come last in an address); Hong Kong beats China and Northern Ireland beats Ireland."""
    hits = []
    for rx, cc in _ctry:
        for m in rx.finditer(low):
            hits.append((m.start(), cc))
    for m in _iso3.finditer(s):
        hits.append((m.start(), _iso3cc[m.group(1)]))
    ccs = {cc for _, cc in hits}
    if 'HK' in ccs:
        hits = [h for h in hits if h[1] != 'CN']
    if 'GB' in ccs and 'northern ireland' in low:
        hits = [h for h in hits if h[1] != 'IE']
    return max(hits)[1] if hits else None


def _in_country(cc, low):
    for rx, city in _city_in[cc]:
        if rx.search(low):
            return cc, city
    return cc, ('Remote (' + LOCS[cc]['name'] + ')') if 'remote' in low else 'Other'


def place(s):
    """One location string -> (country code or None, city/metro or 'Other')."""
    if not s:
        return None, None
    low = s.lower()
    cc = _named_country(s, low)
    if cc:
        return _in_country(cc, low)
    if _outside.search(low):
        return None, None
    code = _codes.search(s)
    strong_us = _ctry_us.search(low) or _us_tok.search(s) or _states.search(low)
    if code and not strong_us:
        # "Berlin, DE": a two-letter code that is also the country code of a known city there is the country, not a US state
        for rx, c, city in _city_any:
            if c != 'US' and rx.search(low) and code.group(1) == c:
                return c, city
    if strong_us or code:
        for rx, city in _city_in['US']:
            if rx.search(low):
                return 'US', city
        return 'US', 'Remote (US)' if 'remote' in low else 'Other'
    for rx, c, city in _city_any:
        if rx.search(low):
            return c, city
    return None, None


def places(locs):
    out = []
    for l in locs:
        cc, city = place(l)
        if cc and [cc, city] not in out:
            out.append([cc, city])
    # drop a bare 'Other' when the same country also has a named city
    named = {cc for cc, c in out if c != 'Other'}
    return [p for p in out if not (p[1] == 'Other' and p[0] in named)]


# ---- roles ------------------------------------------------------------------------------------------------------

def title_family(title):
    t = title or ''
    if EXCL.search(t):
        return None
    for fid, rx in FAMS:
        if rx.search(t):
            return fid
    return None


def classify(p, src):
    pl = places([l for l in p.get('locs', []) if isinstance(l, str)])
    if not pl:
        return None
    title = re.sub(r'\s+', ' ', (p.get('title') or '')).strip()
    text = p.get('text') or ''
    sids, pairs = skills_in(title + '\n' + text)
    ai_n = sum(1 for s in sids if SKILL[s]['cat'] in AI_CATS)
    fam = title_family(title)
    if fam == 'ai-data-engineer' and ai_n < 2:
        fam = None
    if fam:
        tier = 'core'
    elif ai_n >= 2:
        tier = 'augmented'
    else:
        return None
    note_unmatched(text)
    return {'id': f"{src['company']}:{p['id']}", 'company': src['company'], 'src': src['ats'], 'title': title[:160],
            'fam': fam, 'tier': tier, 'places': pl, 'posted': p.get('posted'), 'url': p.get('url'),
            'skills': sids, 'eo': pairs, 'has_text': len(text) > 200}


# ---- schema.org JobPosting ----------------------------------------------------------------------------------------
LD = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)


def jsonld_jobposting(page):
    for block in LD.findall(page):
        try:
            d = json.loads(block.strip())
        except Exception:  # noqa: BLE001
            continue
        stack = d if isinstance(d, list) else [d]
        while stack:
            x = stack.pop()
            if isinstance(x, dict) and '@graph' in x:
                stack += x['@graph']
            t = x.get('@type') if isinstance(x, dict) else None
            if t == 'JobPosting' or (isinstance(t, list) and 'JobPosting' in t):
                locs = []
                jl = x.get('jobLocation') or []
                for l in (jl if isinstance(jl, list) else [jl]):
                    a = (l or {}).get('address') or {}
                    if isinstance(a, dict):
                        c = a.get('addressCountry')
                        c = c.get('name') if isinstance(c, dict) else c
                        locs.append(', '.join(str(v) for v in (a.get('addressLocality'), a.get('addressRegion'), c) if v))
                if x.get('jobLocationType') == 'TELECOMMUTE':
                    for r in (x.get('applicantLocationRequirements') or []):
                        if isinstance(r, dict):
                            locs.append('Remote ' + str(r.get('name', '')))
                ident = x.get('identifier')
                ident = ident.get('value') if isinstance(ident, dict) else ident
                from html import unescape
                desc = re.sub(r'<[^>]+>', ' ', unescape(x.get('description') or ''))
                return {'id': ident or x.get('url') or x.get('title'), 'title': unescape(x.get('title') or ''), 'locs': locs,
                        'posted': (x.get('datePosted') or '')[:10] or None, 'text': desc}
    return None
