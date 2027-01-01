"""Periscope collector: reads every source in research/periscope/sources.json, keeps AI-related postings in India, the US
the UAE, Europe and APAC (research/periscope/roles.json), extracts skills in memory and writes one line per posting to periscope-raw/postings.jsonl (no descriptions).

Polite by design: requests to one platform are serialised (workers share a lock per platform group), at least 1 s apart,
honest User-Agent, and a 429 answer makes the collector wait (Retry-After) rather than retry faster.
Usage: python3 agents/periscope/collect.py [source-id ...]
"""
import html, json, os, re, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, quote
import xml.etree.ElementTree as ET
import requests

sys.path.insert(0, os.path.dirname(__file__))
import extract  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
OUT = os.path.join(ROOT, 'periscope-raw')
UA = 'Mozilla/5.0 (compatible; TalentHubwayPeriscope/0.1; +https://talenthubway.com)'
S = requests.Session()
S.headers.update({'User-Agent': UA, 'Accept-Language': 'en'})
GAP = 1.2
GAPS = {'myworkdayjobs.com': 3.0}  # Workday answers 429 to sustained traffic; one shared, slow queue
_locks, _glock, _last = {}, threading.Lock(), {}
SEARCH_QUERIES = ['machine learning', 'artificial intelligence', 'data scientist', 'LLM', 'deep learning', 'computer vision']
WD_QUERIES = ['machine learning', 'artificial intelligence', 'data scientist', 'generative AI']  # Workday / Oracle keyword search
AI_QUERIES = ['machine learning', 'artificial intelligence', 'generative AI', 'LLM', 'data scientist', 'deep learning',
              'computer vision', 'NLP', 'MLOps', 'AI engineer', 'applied scientist', 'research scientist']


def group(url):
    h = urlparse(url).netloc
    for g in ('myworkdayjobs.com', 'greenhouse.io', 'lever.co', 'ashbyhq.com', 'smartrecruiters.com', 'workable.com', 'oraclecloud.com'):
        if h.endswith(g):
            return g
    return h


class RobotsDisallowed(Exception):
    pass


BOT = 'TalentHubwayPeriscope'


def req(url, method='GET', tries=4, **kw):
    if not url.endswith('/robots.txt') and not robots_allows(url)[0]:
        raise RobotsDisallowed(f'robots.txt disallows {url}')
    g = group(url)
    with _glock:
        lock = _locks.setdefault(g, threading.Lock())
    for attempt in range(tries):
        with lock:
            wait = _last.get(g, 0) + GAPS.get(g, GAP) - time.time()
            if wait > 0:
                time.sleep(wait)
            try:
                r = S.request(method, url, timeout=40, **kw)
            except Exception as e:  # noqa: BLE001
                r = None
                err = str(e)[:200]
            _last[g] = time.time()
            if r is not None and r.status_code == 429:
                ra = r.headers.get('Retry-After', '')
                pause = min(int(ra) if ra.isdigit() else 45 * (attempt + 1), 180)
                _last[g] = time.time() + pause  # everyone on this platform waits, the lock is released
                continue
        if r is not None and r.status_code == 429:
            continue
        if r is None:
            if attempt == tries - 1:
                raise RuntimeError(err)
            time.sleep(5)
            continue
        return r
    raise RuntimeError(f'429 (too many requests) after {tries} tries: {url}')


def jget(url, **kw):
    r = req(url, **kw)
    r.raise_for_status()
    return r.json()


def text_of(h):
    h = html.unescape(h or '')
    h = re.sub(r'<(script|style)[^>]*>.*?</\1>', ' ', h, flags=re.S | re.I)
    h = re.sub(r'<br\s*/?>|</p>|</li>|</div>|</h\d>', '\n', h, flags=re.I)
    h = re.sub(r'<[^>]+>', ' ', h)
    return re.sub(r'[ \t\r\f\v]+', ' ', html.unescape(h))


def iso(x):
    if not x:
        return None
    if isinstance(x, (int, float)):
        return time.strftime('%Y-%m-%d', time.gmtime(x / 1000 if x > 1e11 else x))
    m = re.search(r'\d{4}-\d{2}-\d{2}', str(x))
    return m.group(0) if m else None


# ---------------------------------------------------------------- adapters: each yields dicts
# keys: id, title, locs (list of strings), url, posted, text (description, used in memory only)

def a_greenhouse(src):
    d = jget(f"https://boards-api.greenhouse.io/v1/boards/{src['key']}/jobs?content=true")
    for j in d.get('jobs', []):
        locs = [(j.get('location') or {}).get('name', '')] + [o.get('name', '') + ' ' + (o.get('location') or '') for o in j.get('offices', [])]
        url = j.get('absolute_url') or ''
        host = urlparse(url).netloc.lower()
        if not host.endswith('greenhouse.io') and not any(t in host for t in name_tokens(src)):
            # the board points to a third-party careers page host (for example careerpuck.com): link the employer's own
            # Greenhouse board instead, so evidence stays on the employer's careers system
            url = f"https://job-boards.greenhouse.io/{src['key']}/jobs/{j['id']}"
        yield {'id': j['id'], 'title': j['title'], 'locs': locs, 'url': url, 'posted': iso(j.get('first_published') or j.get('updated_at')),
               'text': text_of(j.get('content'))}


def a_lever(src):
    d = jget(f"https://api.lever.co/v0/postings/{src['key']}?mode=json")
    for j in d:
        c = j.get('categories') or {}
        locs = [c.get('location', '')] + (c.get('allLocations') or []) + [j.get('country') or '']
        body = (j.get('descriptionPlain') or '') + '\n' + '\n'.join(l.get('text', '') + ' ' + text_of(l.get('content')) for l in j.get('lists', []))
        yield {'id': j['id'], 'title': j['text'], 'locs': locs, 'url': j.get('hostedUrl'), 'posted': iso(j.get('createdAt')), 'text': body}


def a_ashby(src):
    d = jget(f"https://api.ashbyhq.com/posting-api/job-board/{src['key']}")
    for j in d.get('jobs', []):
        if j.get('isListed') is False:
            continue
        addr = ((j.get('address') or {}).get('postalAddress') or {})
        locs = [j.get('location', ''), ', '.join(x for x in (addr.get('addressLocality'), addr.get('addressRegion'), addr.get('addressCountry')) if x)]
        locs += [s.get('location', '') for s in j.get('secondaryLocations', [])]
        if j.get('isRemote'):
            locs.append('Remote ' + (addr.get('addressCountry') or ''))
        yield {'id': j['id'], 'title': j['title'], 'locs': locs, 'url': j.get('jobUrl'), 'posted': iso(j.get('publishedAt')),
               'text': j.get('descriptionPlain') or text_of(j.get('descriptionHtml'))}


def a_smartrecruiters(src):
    off, seen = 0, 0
    while True:
        d = jget(f"https://api.smartrecruiters.com/v1/companies/{src['key']}/postings?limit=100&offset={off}")
        content = d.get('content', [])
        for j in content:
            loc = j.get('location') or {}
            locs = [', '.join(x for x in (loc.get('city'), loc.get('region'), loc.get('country')) if x)]
            title = j.get('name', '')
            text = ''
            if extract.title_family(title) or d.get('totalFound', 0) <= 400:
                try:
                    det = jget(f"https://api.smartrecruiters.com/v1/companies/{src['key']}/postings/{j['id']}")
                    secs = (det.get('jobAd') or {}).get('sections') or {}
                    text = '\n'.join(text_of((v or {}).get('text')) for v in secs.values())
                except Exception:  # noqa: BLE001
                    pass
            yield {'id': j['id'], 'title': title, 'locs': locs, 'url': f"https://jobs.smartrecruiters.com/{src['key']}/{j['id']}",
                   'posted': iso(j.get('releasedDate')), 'text': text}
        seen += len(content)
        off += 100
        if not content or seen >= d.get('totalFound', 0) or off > 3000:
            break


def a_workable(src):
    token, n = None, 0
    while True:
        body = {'query': '', 'location': [], 'department': [], 'worktype': [], 'remote': []}
        if token:
            body['token'] = token
        d = jget(f"https://apply.workable.com/api/v3/accounts/{src['key']}/jobs", method='POST', json=body)
        for j in d.get('results', []):
            loc = j.get('location') or {}
            locs = [', '.join(x for x in (loc.get('city'), loc.get('region'), loc.get('country')) if x)]
            text = ''
            try:
                det = jget(f"https://apply.workable.com/api/v2/accounts/{src['key']}/jobs/{j['shortcode']}")
                text = text_of(det.get('description', '') + det.get('requirements', ''))
            except Exception:  # noqa: BLE001
                pass
            yield {'id': j['shortcode'], 'title': j['title'], 'locs': locs, 'url': f"https://apply.workable.com/{src['key']}/j/{j['shortcode']}/",
                   'posted': iso(j.get('published')), 'text': text}
        token = d.get('nextPage')
        n += 1
        if not token or n > 30:
            break


WD_COUNTRY = re.compile(r'\b(india|united states|usa|us|united arab emirates|uae|ind|are)\b', re.I)  # plus every country extract.place knows


def a_workday(src):
    tenant, wd, site = src['key'].split('/')
    base = f'https://{tenant}.{wd}.myworkdayjobs.com'
    api = f'{base}/wday/cxs/{tenant}/{site}'
    hdr = {'Accept': 'application/json', 'Content-Type': 'application/json'}
    found = {}
    for q in WD_QUERIES:
        off = 0
        while off < 200 and not late(src):
            d = jget(f'{api}/jobs', method='POST', headers=hdr, json={'appliedFacets': {}, 'limit': 20, 'offset': off, 'searchText': q})
            posts = d.get('jobPostings', [])
            for p in posts:
                if p.get('externalPath'):
                    found.setdefault(p['externalPath'], p)
            off += 20
            if len(posts) < 20 or off >= (d.get('total') or 0):
                break
    details = 0
    for path, p in found.items():
        lt = p.get('locationsText', '')
        if not (WD_COUNTRY.search(lt) or extract.place(lt)[0] or re.search(r'\d+ Locations', lt)):
            continue
        if not (extract.title_family(p.get('title', '')) or AI_SLUG.search(p.get('title', ''))):
            continue
        details += 1
        if details > 150 or late(src):
            break
        try:
            det = jget(f'{api}{path}', headers=hdr).get('jobPostingInfo', {})
        except Exception:  # noqa: BLE001
            continue
        locs = [det.get('location', lt)] + (det.get('additionalLocations') or []) + [((det.get('country') or {}).get('descriptor') or '')]
        yield {'id': det.get('jobReqId') or path, 'title': det.get('title') or p.get('title'), 'locs': locs,
               'url': det.get('externalUrl') or f'{base}/{site}{path}', 'posted': iso(det.get('startDate')),
               'text': text_of(det.get('jobDescription'))}


def a_oracle(src):
    host, site = src['key'].split('/')
    found = {}
    for q in SEARCH_QUERIES:
        off = 0
        while off < 500 and not late(src):
            u = (f'https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList'
                 f'&finder=findReqs;siteNumber={site},keyword={quote(q)},limit=50,offset={off},sortBy=POSTING_DATES_DESC')
            items = jget(u).get('items', [])
            reqs = items[0].get('requisitionList', []) if items else []
            for r in reqs:
                found.setdefault(r['Id'], r)
            off += 50
            if len(reqs) < 50:
                break
    for rid, r in found.items():
        if late(src):
            break
        locs = [r.get('PrimaryLocation', '')] + [s.get('Name', '') for s in (r.get('secondaryLocations') or [])] + [r.get('PrimaryLocationCountry') or '']
        if not any(extract.place(l)[0] for l in locs if l):
            continue
        text = ''
        try:
            du = (f'https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&onlyData=true'
                  f'&finder=ById;Id=%22{rid}%22,siteNumber={site}')
            it = jget(du).get('items', [{}])[0]
            text = text_of((it.get('ExternalDescriptionStr') or '') + (it.get('ExternalQualificationsStr') or '') + (it.get('ExternalResponsibilitiesStr') or ''))
        except Exception:  # noqa: BLE001
            pass
        yield {'id': rid, 'title': r.get('Title'), 'locs': locs,
               'url': f'https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}', 'posted': iso(r.get('PostedDate')), 'text': text}


# Countries searched on amazon.jobs: India, the US, the UAE and the European and APAC countries where it lists AI roles.
AMAZON_CC = ('IND', 'USA', 'ARE', 'GBR', 'DEU', 'IRL', 'FRA', 'ESP', 'ITA', 'NLD', 'LUX', 'POL', 'ROU', 'CZE', 'SWE', 'AUT', 'BEL',
             'CHE', 'FIN', 'DNK', 'NOR', 'PRT', 'GRC', 'TUR', 'JPN', 'AUS', 'SGP', 'KOR', 'CHN', 'TWN', 'NZL', 'MYS', 'IDN', 'PHL', 'VNM',
             'THA', 'HKG')


def a_amazon(src):
    seen = set()
    for q in AI_QUERIES:
        for cc in AMAZON_CC:
            off = 0
            while off < 1000 and not late(src):
                u = (f'https://www.amazon.jobs/en/search.json?base_query={quote(q)}&normalized_country_code%5B%5D={cc}'
                     f'&result_limit=100&offset={off}&sort=recent')
                d = jget(u)
                jobs = d.get('jobs', [])
                for j in jobs:
                    if j['id_icims'] in seen:
                        continue
                    seen.add(j['id_icims'])
                    locs = [j.get('normalized_location') or j.get('location', '')] + [l if isinstance(l, str) else '' for l in (j.get('locations') or [])]
                    body = text_of(j.get('description', '')) + '\n' + text_of(j.get('basic_qualifications', '')) + '\n' + text_of(j.get('preferred_qualifications', ''))
                    yield {'id': j['id_icims'], 'title': j['title'], 'locs': locs + [j.get('country_code', '')],
                           'url': 'https://www.amazon.jobs' + j.get('job_path', ''), 'posted': iso(j.get('posted_date')), 'text': body}
                off += 100
                if len(jobs) < 100 or off >= d.get('hits', 0):
                    break


APPLE_SLUG = re.compile(r'machine-learning|\bml\b|-ml-|ai-|-ai\b|artificial|data-scien|deep-learning|computer-vision|nlp|natural-language|llm|generative|siri|research-scien|applied-scien|perception|speech|foundation-model|mlops|inference', re.I)


APPLE_LOCALES = ('en-us', 'en-in', 'en-ae', 'en-gb', 'de-de', 'fr-fr', 'en-ie', 'it-it', 'es-es', 'nl-nl', 'de-ch', 'sv-se',
                 'en-sg', 'en-au', 'ja-jp', 'ko-kr', 'zh-cn', 'zh-tw', 'en-hk', 'en-my', 'en-nz')


def a_apple(src):
    urls = []
    for loc in APPLE_LOCALES:
        try:
            r = req(f'https://jobs.apple.com/sitemap/sitemap-jobs-{loc}.xml')
            if r.status_code != 200:
                continue
            urls += re.findall(r'<loc>([^<]+)</loc>', r.text)
        except Exception:  # noqa: BLE001
            continue
    allu = len(urls)
    urls = [u for u in dict.fromkeys(urls) if '/details/' in u and APPLE_SLUG.search(u.rsplit('/details/', 1)[1])]
    src['_dbg'].update(sitemap_urls=allu, ai_slug=len(urls), sample=urls[:2])
    for k, u in enumerate(urls[:int(src.get('max_pages', 700))]):
        if late(src):
            break
        try:
            r = req(u)
            if r.status_code != 200:
                continue
        except Exception:  # noqa: BLE001
            continue
        jp = extract.jsonld_jobposting(r.text) or apple_hydration(r.text)
        if k < 2:
            src['_dbg'].setdefault('page_hints', []).append([x for x in ('application/ld+json', '__staticRouterHydrationData', 'jobsData', '__NEXT_DATA__') if x in r.text])
        if jp:
            src['_dbg']['parsed'] = src['_dbg'].get('parsed', 0) + 1
            yield jp | {'url': u}


def apple_hydration(page):
    m = re.search(r'__staticRouterHydrationData\s*=\s*JSON\.parse\("(.*?)"\);', page, re.S)
    if not m:
        return None
    try:
        d = json.loads(json.loads('"' + m.group(1) + '"'))
    except Exception:  # noqa: BLE001
        return None
    stack, job = [d], None
    while stack and not job:
        x = stack.pop()
        if isinstance(x, dict):
            if 'postingTitle' in x and ('description' in x or 'jobSummary' in x):
                job = x
            else:
                stack += list(x.values())
        elif isinstance(x, list):
            stack += x
    if not job:
        return None
    locs = [', '.join(str(v) for v in (l.get('name'), l.get('stateProvince'), l.get('countryName')) if v) for l in job.get('locations') or [] if isinstance(l, dict)]
    text = ' '.join(text_of(str(job.get(k) or '')) for k in ('jobSummary', 'description', 'minimumQualifications', 'preferredQualifications', 'responsibilities'))
    return {'id': job.get('positionId') or job.get('id') or job.get('postingTitle'), 'title': job.get('postingTitle'), 'locs': locs,
            'posted': iso(job.get('postDateInGMT') or job.get('postingDate')), 'text': text}


AI_SLUG = re.compile(r'machine[-_ ]?learning|(^|[-_/ ])(ml|ai|llm|nlp|mlops|genai|gen-ai)([-_/ ]|$)|artificial[-_ ]intelligence|data[-_ ]scien|'
                     r'deep[-_ ]learning|computer[-_ ]vision|natural[-_ ]language|generative|research[-_ ]scien|applied[-_ ]scien|'
                     r'perception|speech|foundation[-_ ]model|inference|prompt|agentic|neural|analytics[-_ ]engineer|data[-_ ]engineer', re.I)
JOBURL = re.compile(r'/(job|jobs|details|position|positions|opening|openings|vacancy|vacancies|requisition|career|careers)/|[?&](jobid|job_id|gh_jid|id)=|/j/', re.I)
_robots, _rlock = {}, threading.Lock()


def robots_allows(url):
    """RFC 9309: 2xx = follow the rules; 4xx = no rules (allowed); 5xx or unreachable = disallow everything."""
    import urllib.robotparser as rp
    pu = urlparse(url)
    base = f'{pu.scheme}://{pu.netloc}'
    with _rlock:
        parser = _robots.get(base)
    if parser is None:
        parser = rp.RobotFileParser()
        parser.sitemaps_ = []
        try:
            r = req(base + '/robots.txt', tries=2)
            if 200 <= r.status_code < 300:
                parser.parse(r.text.splitlines())
                parser.sitemaps_ = re.findall(r'(?im)^\s*sitemap:\s*(\S+)', r.text)
            elif 400 <= r.status_code < 500:
                parser.parse([])
            else:
                parser.disallow_all = True
        except Exception:  # noqa: BLE001
            parser.disallow_all = True
        with _rlock:
            _robots[base] = parser
    return parser.can_fetch(BOT, url), parser


def sitemap_urls(base, limit_files=40):
    ok, parser = robots_allows(base + '/')
    todo = list(dict.fromkeys(getattr(parser, 'sitemaps_', []) + [base + '/sitemap.xml', base + '/sitemap_index.xml']))
    seen, pages, n = set(), [], 0
    while todo and n < limit_files:
        u = todo.pop(0)
        if u in seen:
            continue
        seen.add(u)
        n += 1
        try:
            r = req(u, tries=1)
        except Exception:  # noqa: BLE001
            continue
        if r.status_code != 200 or '<loc>' not in r.text:
            continue
        locs = [html.unescape(x.strip()) for x in re.findall(r'<loc>\s*([^<]+?)\s*</loc>', r.text)]
        if '<sitemapindex' in r.text[:3000]:
            # job-related child sitemaps first
            locs.sort(key=lambda x: 0 if re.search(r'job|career|position|requisition|detail', x, re.I) else 1)
            todo = [x for x in locs if x not in seen] + todo
        else:
            pages += locs
    return pages


def a_sitemap(src):
    base = src['key'].rstrip('/')
    if src.get('sitemap'):  # a known job sitemap (for example Meta's /jobsearch/sitemap.xml)
        r = req(src['sitemap'], tries=2)
        allu = [html.unescape(x.strip()) for x in re.findall(r'<loc>\s*([^<]+?)\s*</loc>', r.text)] if r.status_code == 200 else []
    else:
        allu = list(dict.fromkeys(sitemap_urls(base)))
    jobu = [u for u in allu if (re.search(src['job_rx'], u) if src.get('job_rx') else JOBURL.search(u))]
    # job URLs without a title in them (numeric ids) cannot be pre-filtered: every job page is read, up to max_pages
    urls = jobu if src.get('slug_filter') is False else [u for u in jobu if AI_SLUG.search(urlparse(u).path + ' ' + urlparse(u).query)]
    src['_dbg'].update(sitemap_urls=len(allu), job_like=len(jobu), ai_slug=len(urls), sample=(jobu or allu)[:3])
    # prefer English pages when a site lists every language
    en = [u for u in urls if re.search(r'/(en|en[-_][a-z]{2}|us/en|global/en|en_US)(/|$)', u, re.I)]
    if len(en) >= 20:
        urls = en
    taken = 0
    for u in urls:
        if taken >= int(src.get('max_pages', 350)) or late(src):
            break
        if not robots_allows(u)[0]:
            src['_dbg']['robots_blocked'] = src['_dbg'].get('robots_blocked', 0) + 1
            continue  # never read a disallowed page
        try:
            r = req(u, tries=2)
        except Exception:  # noqa: BLE001
            continue
        taken += 1
        src['_dbg']['fetched'] = taken
        if r.status_code != 200:
            src['_dbg']['non200'] = src['_dbg'].get('non200', 0) + 1
            continue
        jp = extract.jsonld_jobposting(r.text)
        if jp:
            src['_dbg']['jsonld'] = src['_dbg'].get('jsonld', 0) + 1
            yield jp | {'url': u}


def a_jibe(src):
    """Jibe careers sites (careers.amd.com and others): the site's own /api/jobs search, keyword by keyword."""
    host = src['key']
    seen = set()
    for q in AI_QUERIES:
        page = 1
        while page <= 10 and not late(src):
            d = jget(f'https://{host}/api/jobs?keywords={quote(q)}&page={page}&limit=100')
            jobs = d.get('jobs', [])
            for j in jobs:
                x = j.get('data') or {}
                rid = x.get('req_id') or x.get('slug')
                if not rid or rid in seen:
                    continue
                seen.add(rid)
                locs = [x.get('full_location') or '', x.get('location_name') or '',
                        ', '.join(v for v in (x.get('city'), x.get('state'), x.get('country')) if v)]
                url = ((x.get('meta_data') or {}).get('canonical_url')) or f'https://{host}/jobs/{x.get("slug")}'
                body = '\n'.join(text_of(x.get(k) or '') for k in ('description', 'responsibilities', 'qualifications'))
                yield {'id': rid, 'title': x.get('title', ''), 'locs': locs, 'url': url, 'posted': iso(x.get('posted_date')), 'text': body}
            page += 1
            if len(jobs) < 100 or len(seen) >= int(d.get('totalCount') or 0):
                break


def _xml_field(block, tag):
    m = re.search(rf'<{tag}>\s*(?:<!\[CDATA\[(.*?)\]\]>|([^<]*))\s*</{tag}>', block, re.S | re.I)
    return html.unescape((m.group(1) if m and m.group(1) is not None else (m.group(2) if m else '')) or '').strip()


def a_jobxml(src):
    """A careers site's own XML job feed (<source><job>...</job></source>, the format job sites publish for search engines)."""
    r = req(src['key'], tries=2)
    r.raise_for_status()
    blocks = re.findall(r'<job>(.*?)</job>', r.text, re.S)
    src['_dbg'].update(jobs_in_feed=len(blocks))
    for b in blocks:
        title = _xml_field(b, 'title')
        url = _xml_field(b, 'url')
        if not url:
            continue
        locs = [', '.join(v for v in (_xml_field(b, 'city'), _xml_field(b, 'state'), _xml_field(b, 'country')) if v)]
        body = text_of(_xml_field(b, 'description'))
        yield {'id': _xml_field(b, 'referencenumber') or url, 'title': title, 'locs': locs, 'url': url,
               'posted': iso(_xml_field(b, 'date')) if re.search(r'\d{4}-\d{2}-\d{2}', _xml_field(b, 'date')) else _rfc822(_xml_field(b, 'date')),
               'text': body}


def _rfc822(x):
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(x).strftime('%Y-%m-%d')
    except Exception:  # noqa: BLE001
        return None


def a_avature(src):
    """Avature careers portals (apply.deloitte.com and others): the portal's own RSS search feed for AI keywords, then each job
    page, which carries schema.org JobPosting."""
    base = src['key'].rstrip('/')  # e.g. https://apply.deloitte.com/en_US/careers
    links = {}
    for q in AI_QUERIES:
        off = 0
        while off < 500 and not late(src):
            r = req(f'{base}/SearchJobs/feed/?search={quote(q)}&jobRecordsPerPage=50&jobOffset={off}', tries=2)
            if r.status_code != 200:
                break
            items = re.findall(r'<item>(.*?)</item>', r.text, re.S)
            for it in items:
                u = _xml_field(it, 'link') or _xml_field(it, 'guid')
                if u:
                    links.setdefault(u, _xml_field(it, 'title'))
            off += 50
            if len(items) < 50:
                break
    src['_dbg'].update(feed_links=len(links))
    for k, (u, title) in enumerate(links.items()):
        if k >= int(src.get('max_pages', 400)) or late(src):
            break
        try:
            r = req(u, tries=2)
        except Exception:  # noqa: BLE001
            continue
        if r.status_code != 200:
            continue
        jp = extract.jsonld_jobposting(r.text)
        if k < 2:
            src['_dbg'].setdefault('first', []).append({'locs': (jp or {}).get('locs'), 'ld': re.sub(r'\s+', ' ', (extract.LD.findall(r.text) or [''])[-1])[-700:]})
        if jp and not any(extract.place(l)[0] for l in jp.get('locs') or [] if l):
            # Deloitte's JobPosting markup has no address: read the page's own "Location" field, else the portal's country
            # (src 'country': usijobs.deloitte.com lists only Deloitte USI's offices in India, apply.deloitte.com only US roles)
            plain = re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' | ', r.text)))
            got = [m.group(1) for m in re.finditer(r'(?i)\b(?:work )?locations?\s*:?\s*\|[\s|]*([^|]{3,120})', plain)][:3]
            jp['locs'] = got + ([src['country']] if src.get('country') else [])
            if k < 2:
                src['_dbg'].setdefault('loc_fields', []).append(got)
        if jp:
            yield jp | {'url': u, 'title': jp.get('title') or title}


ITEMPROP = re.compile(r'itemprop="(title|description|datePosted|addressLocality|addressRegion|addressCountry|streetAddress)"[^>]*?(?:content="([^"]*)"[^>]*)?>(.*?)(?=<(?:/span|/div|/p|meta|span itemprop))', re.S | re.I)


def sf_page(t):
    """SuccessFactors Recruiting Marketing job page: schema.org JobPosting in microdata (itemprop attributes)."""
    jp = extract.jsonld_jobposting(t)
    if jp:
        return jp
    f = {}
    for m in re.finditer(r'<(\w+)[^>]*itemprop="(title|description|datePosted|addressLocality|addressRegion|addressCountry|postalCode)"([^>]*)>', t, re.I):
        tag, prop, rest = m.group(1), m.group(2), m.group(0)
        cm = re.search(r'content="([^"]*)"', rest)
        if cm:
            val = cm.group(1)
        else:
            end = t.find(f'</{tag}>', m.end()) if prop != 'description' else -1
            if prop == 'description':  # the description block holds nested tags; take until the next itemprop or the job footer
                nxt = re.search(r'<[^>]*(?:itemprop="|class="[^"]*(?:applylink|jobFooter|job-footer))', t[m.end():])
                end = m.end() + (nxt.start() if nxt else 20000)
            val = text_of(t[m.end():end if end > 0 else m.end() + 500])
        f.setdefault(prop, html.unescape(val).strip())
    if not f.get('title'):
        return None
    locs = [', '.join(v for v in (f.get('addressLocality'), f.get('addressRegion'), f.get('addressCountry')) if v)]
    if not locs[0]:
        # Sites that show the place as labelled layout fields ("City: Bengaluru", "India") rather than microdata: offer every
        # short field of the job header; extract.places keeps only recognised places.
        head = t[:t.find('itemprop="description"')] if 'itemprop="description"' in t else t[:60000]
        fields = [html.unescape(x).strip() for x in re.findall(r'<span[^>]*class="rtltextaligneligible"[^>]*>([^<]{2,60})</span>', head)]
        fields = [x for x in fields if x and x != f['title'].strip()]
        locs = [', '.join(fields)] + fields
    return {'id': None, 'title': f['title'], 'locs': locs, 'posted': iso(f.get('datePosted')), 'text': f.get('description', '')}


def a_sfrmk(src):
    """SuccessFactors Recruiting Marketing careers sites (careers.wipro.com, careers.hcltech.com, careers.ey.com ...): the site's
    own job sitemap, AI titles picked from the URL slug, then each job page's schema.org microdata."""
    base = src['key'].rstrip('/')
    r = req(f'{base}/sitemap.xml', tries=2)
    r.raise_for_status()
    urls = [html.unescape(u) for u in re.findall(r'<loc>\s*([^<]+?)\s*</loc>', r.text)]
    jobs = [u for u in urls if '/job/' in u]
    ai = [u for u in jobs if AI_SLUG.search(urlparse(u).path.replace('-', ' '))]
    src['_dbg'].update(sitemap_urls=len(urls), job_urls=len(jobs), ai_slug=len(ai), sample=ai[:2])
    for k, u in enumerate(ai):
        if k >= int(src.get('max_pages', 400)) or late(src):
            break
        try:
            r = req(u, tries=2)
        except Exception:  # noqa: BLE001
            continue
        if r.status_code != 200:
            continue
        jp = sf_page(r.text)
        if jp and not any(extract.place(l)[0] for l in jp['locs'] if l):
            jp['locs'].append(re.sub(r'[-_/]', ' ', urlparse(u).path))  # Wipro-style slugs carry the place: /job/Bengaluru-...-IND-560035/
        if k < 1:
            i = r.text.find('itemprop')
            src['_dbg']['page_snippet'] = re.sub(r'\s+', ' ', r.text[max(0, i - 200):i + 1500]) if i >= 0 else r.text[:300]
        if jp:
            src['_dbg']['parsed'] = src['_dbg'].get('parsed', 0) + 1
            yield jp | {'id': urlparse(u).path, 'url': r.url if r.url.startswith(base) else u}


CG_COUNTRIES = {'in-en': 'India', 'us-en': 'United States', 'ae-en': 'United Arab Emirates', 'gb-en': 'United Kingdom',
                'ie-en': 'Ireland', 'de-de': 'Germany', 'fr-fr': 'France', 'nl-nl': 'Netherlands', 'be-en': 'Belgium',
                'ch-en': 'Switzerland', 'at-de': 'Austria', 'es-es': 'Spain', 'pt-pt': 'Portugal', 'it-it': 'Italy',
                'se-en': 'Sweden', 'no-en': 'Norway', 'dk-en': 'Denmark', 'fi-en': 'Finland', 'pl-pl': 'Poland',
                'cz-en': 'Czechia', 'ro-en': 'Romania', 'lu-en': 'Luxembourg', 'au-en': 'Australia', 'nz-en': 'New Zealand',
                'sg-en': 'Singapore', 'jp-ja': 'Japan', 'cn-zh': 'China', 'hk-en': 'Hong Kong', 'tw-en': 'Taiwan',
                'my-en': 'Malaysia', 'vn-en': 'Vietnam', 'ph-en': 'Philippines', 'kr-en': 'South Korea'}


def a_capgemini(src):
    """Capgemini's own job-search API behind capgemini.com/careers/join-capgemini/job-search/ (its robots.txt has no rules)."""
    api = src['key'].rstrip('/')
    seen = set()
    for q in AI_QUERIES:
        for code, country in CG_COUNTRIES.items():
            page = 1
            while page <= 10 and not late(src):
                try:  # a country code the API does not know answers with an error; skip that country
                    d = jget(f'{api}/job-search?page={page}&size=100&search={quote(q)}&country_code={code}')
                except Exception:  # noqa: BLE001
                    break
                rows = d.get('data', [])
                for j in rows:
                    if j['id'] in seen or not j.get('apply_job_url'):
                        continue
                    seen.add(j['id'])
                    yield {'id': j['id'], 'title': j.get('title', ''), 'locs': [f"{j.get('location') or ''}, {country}"],
                           'url': j['apply_job_url'], 'posted': iso(j.get('indexed_at') or j.get('updated_at')),
                           'text': j.get('description_stripped') or text_of(j.get('description'))}
                page += 1
                if len(rows) < 100:
                    break


ADAPTERS = {'sitemap': a_sitemap, 'greenhouse': a_greenhouse, 'lever': a_lever, 'ashby': a_ashby, 'smartrecruiters': a_smartrecruiters,
            'workable': a_workable, 'workday': a_workday, 'oracle': a_oracle, 'amazon': a_amazon, 'apple': a_apple,
            'jibe': a_jibe, 'jobxml': a_jobxml, 'avature': a_avature, 'sfrmk': a_sfrmk, 'capgemini': a_capgemini}


def name_tokens(src):
    toks = {src['company'].split('-')[0]}
    w = re.sub(r'\(.*?\)', '', src.get('name', '')).strip().split()
    if w:
        toks.add(w[0].lower())
    toks.add(re.sub(r'[^a-z0-9]', '', src.get('name', '').lower()))
    return {t for t in toks if len(t) >= 3}


BUDGET = int(os.environ.get('PERISCOPE_SOURCE_BUDGET', '1500'))  # seconds per source
BUDGET_SLOW = {'oracle': 3000, 'workday': 3000, 'apple': 3000, 'sfrmk': 2400, 'avature': 2400}


def split_sentences(t):
    return [x.strip() for x in re.split(r'(?<=[.!?])\s+|\n+', t) if len(x.strip()) > 25]


def late(src):
    return time.time() > src.get('_deadline', float('inf'))


def split_entity(rec, src):
    """One careers site can serve several legal entities of a firm (EY's site lists EY GDS and EY India jobs; Deloitte US's lists
    Deloitte USI jobs in India). A source's 'split' rules, tried in order, give such a posting to the entity it belongs to:
    'rx' is matched on the job title and URL, 'cc' on the posting's countries (and keeps only those places). No rule = the
    source's own company."""
    for r in src.get('split') or []:
        if r.get('rx') and not re.search(r['rx'], (rec['title'] or '') + ' ' + (rec.get('url') or ''), re.I):
            continue
        if r.get('cc'):
            pl = [p for p in rec['places'] if p[0] in r['cc']]
            if not pl:
                continue
            rec['places'] = pl
        rec['company'] = r['company']
        rec['id'] = r['company'] + ':' + rec['id'].split(':', 1)[1]
        return rec
    return rec


def run_source(src):
    t0, kept, seen, err, named = time.time(), [], 0, None, 0
    src['_deadline'] = t0 + int(src.get('budget') or BUDGET_SLOW.get(src['ats'], BUDGET))
    toks = name_tokens(src)
    src['_dbg'] = {}
    buf = []
    try:
        for p in ADAPTERS[src['ats']](src):
            seen += 1
            if src.get('verify'):
                low = ((p.get('text') or '') + ' ' + (p.get('url') or '')).lower()
                named += any(t in low for t in toks)
            buf.append(p)
            if time.time() - t0 > int(src.get('budget') or BUDGET_SLOW.get(src['ats'], BUDGET)):
                err = 'stopped at the time budget (partial)'
                break
    except RobotsDisallowed as e:
        err = f'robots.txt: {str(e)[:200]}'
    except Exception as e:  # noqa: BLE001
        err = f'{type(e).__name__}: {str(e)[:200]}'
    # Company boilerplate ("About us", benefits, equal-opportunity text) repeats in most postings and would make its words look
    # like skills. Drop any sentence that appears in more than 30% of this source's postings before reading skills.
    common = set()
    if len(buf) >= 8:
        cnt = {}
        for p in buf:
            for sen in set(split_sentences(p.get('text') or '')):
                cnt[sen] = cnt.get(sen, 0) + 1
        common = {k for k, v in cnt.items() if v > 0.3 * len(buf)}
    for p in buf:
        if common:
            p['text'] = '\n'.join(x for x in split_sentences(p.get('text') or '') if x not in common)
        rec = extract.classify(p, src)
        if rec:
            kept.append(split_entity(rec, src))
    if src.get('verify') and seen and named < max(2, 0.2 * seen):
        err, kept = f'verify failed: company name in {named} of {seen} postings', []
    st = {'boilerplate_sentences': len(common), 'debug': src.get('_dbg') or None, 'source': src['id'], 'company': src['company'], 'ats': src['ats'], 'seen': seen, 'kept': len(kept),
          'secs': round(time.time() - t0), 'error': err}
    print(json.dumps(st), flush=True)
    os.makedirs(os.path.join(OUT, 'parts'), exist_ok=True)
    with open(os.path.join(OUT, 'parts', src['id'].replace(':', '_').replace('/', '_') + '.jsonl'), 'w') as f:
        for r in kept:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    return kept, st


def main():
    srcs = json.load(open(os.path.join(ROOT, 'research/periscope/sources.json')))['sources']
    only = set(sys.argv[1:])
    srcs = [s for s in srcs if s.get('active', True) and (not only or s['id'] in only or s['company'] in only)]
    os.makedirs(OUT, exist_ok=True)
    allrecs, stats = [], []
    # slow platforms (Workday, Oracle) each get a worker from the start; everything else shares a second pool
    slow = [x for x in srcs if x['ats'] in ('workday', 'oracle')]
    fast = [x for x in srcs if x['ats'] not in ('workday', 'oracle')]
    with ThreadPoolExecutor(max_workers=max(1, len(slow))) as ex_s, ThreadPoolExecutor(max_workers=12) as ex_f:
        futs = [ex_s.submit(run_source, x) for x in slow] + [ex_f.submit(run_source, x) for x in fast]
        for f in futs:
            kept, st = f.result()
            allrecs += kept
            stats.append(st)
    # de-duplicate across queries/sources by url
    uniq = {}
    for r in allrecs:
        uniq.setdefault(r['url'], r)
    with open(os.path.join(OUT, 'postings.jsonl'), 'w') as f:
        for r in uniq.values():
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    json.dump({'run': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'postings': len(uniq), 'sources': stats,
               'unmatched_terms': extract.unmatched_top(300)}, open(os.path.join(OUT, 'collect-report.json'), 'w'), indent=1)
    print('TOTAL', len(uniq), 'postings from', sum(1 for s in stats if s['kept']), 'sources')


if __name__ == '__main__':
    main()
