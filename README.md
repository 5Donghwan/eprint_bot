# eprint_bot

Utilities for collecting IACR ePrint papers, filtering `Published elsewhere` entries, and maintaining local CSV datasets plus a browsable HTML index.

## What This Repository Does

This project keeps four main datasets:

- `2026_all_papers.csv`: all 2026 ePrint papers collected from the 2026 listing pages
- `2026_interest_papers.csv`: 2026 papers that match the configured interest keywords
- `2025_published_or_accepted.csv`: 2025 papers whose `Publication info` contains `Published elsewhere`
- `2025_interest_papers.csv`: keyword-matched subset of the 2025 `Published elsewhere` list

It also includes:

- `eprint_local_index.html`: a local browsable HTML view with collapsible sections, year filters, venue filters, and keyword filters
- `scrape_eprint.py`: the crawler and CSV update script

## Current Workflow

The script crawls ePrint paper pages directly and extracts:

- paper number
- title
- authors
- abstract
- publication info
- published elsewhere info
- latest date found on the page
- page link
- PDF link

Interest matching is keyword-based and currently focuses on:

- zero-knowledge / zkSNARK / zkSTARK
- polynomial commitments
- blockchain / rollups / smart contracts
- MEV / threshold encryption / DKG / fair ordering

## Commands

Refresh a full year:

```bash
python3 scrape_eprint.py --refresh-year 2026
```

Update recent papers:

```bash
python3 scrape_eprint.py --update-recent
```

Update a custom recent window:

```bash
python3 scrape_eprint.py --update-recent --days 14
```

Fetch a month using OAI-PMH and write month-specific CSV files:

```bash
python3 scrape_eprint.py --refresh-month 2026-03
```

This creates:

- `papers_2026_03.csv`
- `papers_2026_03_interest.csv`

## How `--update-recent` Works

`--update-recent` is incremental.

- It first tries `https://eprint.iacr.org/days/<N>`
- It separates the returned papers into `2025` and `2026`
- It merges new results into existing CSV files using normalized paper numbers
- It refreshes the interest CSVs from the merged data

The local HTML file is not automatically rebuilt by the Python script.

## HTML Index

`eprint_local_index.html` is a static local page with custom client-side controls.

Current UI features:

- collapsible sections
- `Published Elsewhere` combined view
- `Keyword Matches` combined view
- year filter for combined views
- venue filter and venue-based sort for `Published Elsewhere`
- keyword filter and keyword-based sort for `Keyword Matches`
- recent 7-day client-side filtering from the loaded table rows

Because the HTML is static, CSV updates do not automatically change the page contents unless the HTML is rebuilt separately.

## Repository Layout

```text
scrape_eprint.py
eprint_local_index.html
2026_all_papers.csv
2026_interest_papers.csv
2025_published_or_accepted.csv
2025_interest_papers.csv
```

## Notes

- The current scraper logic depends on the live HTML structure of ePrint paper pages.
- `Published elsewhere` classification is based on the paper page `Publication info`.
- Month-based collection uses OAI-PMH because that endpoint supports date-window queries cleanly.
