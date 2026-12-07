# Corresponding Source and Third-Party Source References

DJ-T 1.0.1 is distributed under **GPL-3.0-or-later**.

## DJ-T source

The complete corresponding DJ-T server source, Dockerfile, build instructions,
and notices for the published 1.0.1 images are available at:

```text
https://github.com/mathervius/dj-t/tree/v1.0.1
```

The images were built from that source with:

```sh
docker build --build-arg BUILD_VERSION=1.0.1 -t dj-t:1.0.1 .
```

## Exact runtime base and system components

- Base image: `python:3.12-slim-bookworm`
  pinned by digest `sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df`
- Python: `3.12.16`
- Debian: bookworm 12
- libc6: `2.36-9+deb12u14`
- FFmpeg/ffprobe package: `ffmpeg 7:5.1.9-0+deb12u1`
  (`ffmpeg version 5.1.9-0+deb12u1`)

Debian package copyright files are installed in the image under
`/usr/share/doc/<package>/copyright`.

## Debian and base-image source

- Debian bookworm packages: <https://deb.debian.org/debian/dists/bookworm/>
- Debian source packages: <https://deb.debian.org/debian/dists/bookworm/main/source/>
- Debian snapshot service: <https://snapshot.debian.org/>
- Official Python image build files: <https://github.com/docker-library/python>

## Runtime Python dependencies

Exact runtime versions from the 1.0.1 image:

```text
fastapi==0.115.6
starlette==0.41.3
pydantic==2.14.4
pydantic_core==2.50.5
annotated-types==0.8.0
typing-inspection==0.4.5
typing_extensions==4.16.0
uvicorn==0.34.0
anyio==4.16.0
h11==0.16.0
click==8.5.1
idna==3.21
certifi==2026.10.23
websockets==17.4
uvloop==0.23.0
httptools==0.9.0
watchfiles==1.3.0
python-dotenv==1.2.4
PyYAML==6.0.4
mutagen==1.47.0
```

License and upstream source links are in `THIRD_PARTY_NOTICES.md`. Most are
MIT/BSD/PSF/MPL-compatible; Mutagen is GPL-2.0-or-later and FFmpeg is the Debian
GPL-2.0+ default build, both compatible with this GPL-3.0-or-later distribution.

This page is a source-location record, not legal advice.
