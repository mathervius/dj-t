# Optional chart evidence sources

No chart dataset is shipped in the public repository or container image. The
application accepts an optional operator-supplied gzip/JSON bundle through
`DJT_CHART_DATA`; the bundle is local input, not redistributed by DJ-T.

The source map retained here describes the chart formats understood by the
importer. Operators are responsible for the terms of any bundle they provide.
The public project does not claim redistribution rights for these derived data.

## Supported source names

- `billboard_hot_100` — weekly Hot 100, August 1958 onward
- `billboard_pop_songs` — Pop Airplay
- `billboard_hot_rock_songs` — Hot Rock Songs
- `billboard_hot_country_songs` — Hot Country Songs
- `billboard_hot_rnb_hiphop_songs` — R&B/Hip-Hop Songs
- `billboard_alternative_airplay` — year-end Alternative Airplay

Historical source packaging and parser projects referenced during development
included `utdata/rwd-billboard-data` (MIT packaging),
`pdp2600/chartscraper` (GPL-3.0), and `guoguo12/billboard-charts` (MIT parser).
Those references do not grant redistribution rights to any local bundle.

## Bundle expectations

The importer expects a JSON object with a `records` list. Each record includes
the source name, chart/evidence labels, artist and title, normalized keys,
chart years, year range, peak/weeks fields, and source provenance. See
`docs/CHART_DATA.md` for an example shell wrapper and the support boundary.

## Not claimed

- Chart data is not bundled, downloaded, or fetched at runtime by DJ-T.
- One-hit-wonder classifications and deep cuts are not chart evidence.
- Requests for which no local evidence exists use the station's graceful
  limited/no-chart behavior rather than substituting unrelated tracks.
