# DJ-T chart evidence sources

The application bundles compact, derived chart indexes in gzip JSON. Runtime
research reads these local files and imports them into SQLite; it does not fetch
chart sites per request.

## Billboard Hot 100 — 1958 through current archive

- Source packaging: <https://github.com/utdata/rwd-billboard-data> (MIT)
- Files: `data-out/hot100_archive_1958_2021.csv` and
  `data-out/hot-100-current.csv`
- Pinned commit: `dbfd0f0a96b7073aa3e1b18588c1b956757ab0f7`
- Coverage: August 1958 through the latest rows in the downloaded archive/current
  file. There is **no Hot 100 before August 1958**; no pre-1958 evidence is
  invented.
- Evidence: weekly chart appearances; derived peak, weeks, #1 weeks, chart
  years. This is Hot 100 chart success, not a pure airplay format.

## Pop Airplay, Hot Rock Songs, Hot Country Songs, R&B/Hip-Hop Songs

- Source packaging: <https://github.com/pdp2600/chartscraper>
- Pinned commit: `188e219396572a2d49274c921066d10846c0590d`
- Repository license: **GPL-3.0** (see the upstream `LICENSE.txt`)
- Files:
  - `All_Pop_Songs_from_1992-10-03_to_2018-12-31.csv`
  - `All_Rock_Songs_from_2009-06-20_to_2018-12-31.csv`
  - `All_Country_Songs_from_2011-04-09_to_2018-12-31.csv`
  - `All_Hip_Hop_Songs_from_1958-10-20_to_2018-12-31.csv`
- Bundle coverage:
  - Pop Songs: 1992–2018, airplay
  - Hot Rock Songs: 2009–2018
  - Hot Country Songs: 1958–2018
  - R&B/Hip-Hop Songs: 1958–2018
- Only songs with a peak position of 40 or better are bundled for these four
  formats, keeping the seed practical. The source chart type remains distinct
  from Hot 100.

## Alternative Airplay year-end — 2006–2025

- Billboard year-end Alternative Airplay pages, read through the MIT-licensed
  `guoguo12/billboard-charts` parser during development (commit
  `e9cec750e640e8bc342e063f089de6ee26c9fcdd`).
- Pinned source page pattern:
  `https://www.billboard.com/charts/year-end/{year}/alternative-songs/`.
- Evidence is **year-end rank**, not weekly peak. It is labelled distinctly.
- 1980s/1990s Alternative and Mainstream Rock historical weekly data were not
  available from a reliable bundled source. Those requests use a clearly marked
  Hot 100 fallback when no format-specific evidence exists.

## Unavailable / not claimed

- Mainstream Rock 1981–present: no reliable bundled dataset found.
- Pre-1981 Mainstream Rock: the chart did not exist. Requests such as
  "70s classic rock hits" use a clearly marked Hot 100 fallback.
- Alternative Airplay 1988–2005: no reliable bundled dataset found.
- One-hit-wonder classifications: not implemented.
- Deep cuts: not chart evidence.
