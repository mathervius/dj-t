# Optional Chart Data

DJ-T works without chart data. The public repository and image **do not include**
the Billboard-derived chart bundle. Chart-hit requests remain available, but
without local evidence the station reports a limited/no-evidence state and does
not substitute unrelated tracks as verified hits.

## Supplying a bundle

Place a compatible JSON or gzip JSON bundle on the `/data` volume and point the
container at it:

```yaml
environment:
  DJT_CHART_DATA: /data/charts/billboard_music_charts.json.gz
```

```sh
mkdir -p /srv/dj-t/data/charts
# copy a bundle you are authorized to use to:
# /srv/dj-t/data/charts/billboard_music_charts.json.gz
```

The bundle is imported into SQLite once when the track count changes or the
file changes. Existing imported evidence is not deleted when the bundle is
removed from a later deployment.

Required top-level shape:

```json
{
  "schema": 1,
  "source": "operator_chart_bundle",
  "records": [
    {
      "source": "billboard_hot_100",
      "chart": "hot_100",
      "evidence_type": "billboard_hot_100_chart_success",
      "artist": "Artist",
      "title": "Song",
      "artist_key": "artist",
      "title_key": "song",
      "chart_years": [1999],
      "year_start": 1999,
      "year_end": 1999,
      "peak_position": 1,
      "weeks_on_chart": 10,
      "weeks_at_no1": 2,
      "first_chart_date": "1999-01-01",
      "last_chart_date": "1999-12-31"
    }
  ]
}
```

You are responsible for ensuring the bundle's source and license permit your
use. DJ-T does not fetch chart sites at runtime and does not redistribute chart
data with the public image.

## Existing installations

Schema upgrades preserve previously imported `music_evidence`, match rows, and
station cache/history. Removing the optional bundle does not delete those rows.
