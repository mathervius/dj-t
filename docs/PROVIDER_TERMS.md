# Provider Terms and Data-Handling Notes

This is an engineering review, not legal advice. Public operators remain
responsible for the terms of the providers they enable.

## MusicBrainz

- API metadata is generally CC0, with attribution/identification expectations.
- A contactable `User-Agent` is required; set `DJT_ENRICH_CONTACT` (an email or
  URL) when enrichment is enabled.
- Keep the conservative rate limit and `Retry-After` backoff already implemented.
- Do not ship a personal contact address as a default.
- Do not bundle MusicBrainz response caches or production enrichment data in the
  public repository/image.

## LRCLIB and lyrics.ovh

- These services provide lyrics that may be copyrighted. A public distribution
  must not bundle downloaded lyrics, production lyric caches, or screenshots
  containing substantial lyrics.
- The current public baseline does not include production lyrics or the private
  lyric cache.
- Enabling online lyrics is optional. Review each provider's current terms and
  the copyright status of lyrics in the operator's jurisdiction before enabling
  persistent caching.
- If terms do not permit persistent/redistributed storage, use local/embedded
  lyrics or disable the provider.
- Do not describe cached lyrics as licensed content.

## Deezer

Deezer is not implemented. Current public terms have been reported to require
approved access and to restrict creating a separate local content database. Do
not add Deezer without written approval or a legal review.

## Weather (NWS / Zippopotam)

- Weather is disabled until the operator supplies a ZIP code and timezone.
- NWS requests use the configured contact User-Agent and short timeouts.
- Keep request volumes low and cache forecasts as implemented.
- Confirm current NWS/Zippopotam terms and attribution guidance before a public
  service launch.
- Do not bundle a default ZIP, timezone, place name, or location.

## LLM and TTS providers

- No provider is configured on a fresh installation.
- Credentials come from operator-managed secret files, never from the public
  repository or database.
- OpenAI-compatible endpoints, Ollama, OpenAI Realtime, and ComfyUI/Chatterbox
  are adapters selected by the operator; their terms are separate from DJ-T.
- Do not bundle model weights, voice models, reference voices, or generated
  audio from private production.
- Provider failures must skip commentary and never block music playback.
- Record provider/model/voice provenance in cache metadata and do not reuse audio
  across incompatible provider labels.

## Music files

DJ-T does not bundle a music library. The operator supplies their own audio.
The public distribution does not grant rights to any music, artwork, lyrics,
chart data, or other third-party content.

## App Review demo

The Apple review demo remains external to this public server repository and is
supplied through App Store Connect review information. No demo credentials,
review screenshots, or demo-only assets belong in the public server repository.
