# Asynchronous video result recovery

The Wan async adapter uses AI SDK 7's `experimental_getVideoStatus`. A completed status response contains video results discriminated by `type`:

- `url`: a hosted download URL
- `base64`: inline base64 data
- `binary`: inline binary data

The adapter writes only a validated MP4 to the generated directory. It does not call `startVideo` while checking or downloading an existing operation.

## Download URL allowlist

Provider-returned URLs are untrusted. The downloader accepts HTTPS URLs only and checks the hostname against `VIDEO_RESULT_ALLOWED_HOSTS` before making a request. Redirects are rejected rather than followed.

The default allowlist is:

```text
VIDEO_RESULT_ALLOWED_HOSTS=ai-gateway.vercel.sh
```

If the configured Gateway/model returns a provider-hosted URL instead, add that exact hostname (comma-separated for multiple hosts). Do not add broad wildcards unless you have verified the provider's documented download domain. Never include a URL path, query token, or credential in this variable.

## Size limit

The default maximum result size is 2 GiB:

```text
VIDEO_RESULT_MAX_BYTES=2147483648
```

The limit is enforced for inline data, the response Content-Length when supplied, and streamed URL downloads. The MP4 `ftyp` signature is checked before the artifact is accepted. Flask subsequently uses FFprobe for media metadata validation when available.

## Operational notes

- AI Gateway download URLs may expire; retrieve and persist the result promptly after completion.
- A failed download is a media-recovery failure, not a reason to submit another generation.
- Keep `AI_GATEWAY_API_KEY` and the owner token in the server's secret environment settings.
- Configure private S3-compatible storage for retention across Render restarts/redeploys.
- The allowlist intentionally fails closed. If a provider changes its download hostname, update the allowlist after verifying the domain from current provider documentation.
