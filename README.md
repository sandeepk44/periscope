# Periscope collector

The weekly data collection behind [Periscope](https://talenthubway.com/periscope/) on Talent Hubway: AI job postings in India,
the United States, the United Arab Emirates, Europe and Asia-Pacific, read straight from employers' own careers systems.

## What it does

Every Wednesday before dawn (India time), [the Collect workflow](.github/workflows/collect.yml) runs
`agents/periscope/collect.py`. It reads each source in `research/periscope/sources.json`, keeps AI-related postings in the
countries above (`roles.json`), picks out skills (`skills.json`) and publishes one release, `collect-YYYY-MM-DD`, with:

| File | What it holds |
|---|---|
| `postings.jsonl.gz` | One line per posting: company, title, country and city, role family, AI tier, date posted, skills, link. No job descriptions. |
| `collect-report.json` | Each source's health: postings seen and kept, time taken, any error. |
| `inputs.sha256` | A fingerprint of the source, role and skill lists used. |

Talent Hubway's own weekly Periscope agent downloads the newest release, builds the site data and opens a pull request for
review there. Nothing in this repository changes the site by itself.

## How it collects

- Public careers pages and the public job APIs of careers systems (Greenhouse, Lever, Workday and similar) only. No sign-ins, no
  job boards, no personal data.
- Politely: an honest User-Agent, a pause between requests to the same site, `robots.txt` respected, and a `429` answer makes it
  wait rather than retry faster. That is why the largest employers take the longest.
- A slot does nothing if a release was made in the last 20 hours, or if two attempts already failed that day.

## Changing the sources

`research/periscope/sources.json`, `roles.json` and `skills.json` are copies of the same files in Talent Hubway, where they are
generated. Change them there, then copy them here; Talent Hubway's weekly report says when the two differ.

Run it yourself: `pip install requests && python3 agents/periscope/collect.py` (writes `periscope-raw/`).
