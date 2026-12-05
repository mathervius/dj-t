# Corresponding Source and Third-Party Source References

DJ-T 1.0.0 is distributed under **GPL-3.0-or-later**.

## DJ-T source

The complete corresponding DJ-T server source, Dockerfile, build instructions,
and notices for the published image are available at the same release tag:

```text
https://github.com/mathervius/dj-t/tree/v1.0.0
```

The Docker image is built from that source with:

```sh
docker build --build-arg BUILD_VERSION=1.0.0 -t dj-t:1.0.0 .
```

## Debian and base-image source

The runtime image starts from `python:3.12-slim-bookworm` and installs Debian
bookworm packages, including `ffmpeg`/`ffprobe`. Corresponding source for Debian
packages is available from the Debian archive and its source packages:

- Debian bookworm: <https://deb.debian.org/debian/dists/bookworm/>
- Debian source packages: <https://deb.debian.org/debian/dists/bookworm/main/source/>
- Debian snapshot service: <https://snapshot.debian.org/>
- Debian package copyright files are installed under `/usr/share/doc/` in the
  image.

The Python base image source/build files are available from the official
`docker-library/python` project:

<https://github.com/docker-library/python>

## Upstream components

- FFmpeg: <https://ffmpeg.org/download.html>
- Mutagen: <https://github.com/quodlibet/mutagen>
- Other Python dependencies and licenses: see `THIRD_PARTY_NOTICES.md`

This page is a source-location record, not legal advice.
