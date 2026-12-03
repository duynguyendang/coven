#!/usr/bin/env bash
# Post-deploy check: COVEN_CF_URL must serve /healthz (200) and a login card at /.
# Exit 0 when both hold, 1 otherwise, 2 when COVEN_CF_URL is unset.
url="${COVEN_CF_URL:-}"
if [ -z "$url" ]; then
  echo "cloudflare-url: set COVEN_CF_URL to the Worker URL" >&2
  exit 2
fi
url="${url%/}"

code=$(curl -s -o /dev/null -m 15 -w '%{http_code}' "$url/healthz") || code=000
if [ "$code" != "200" ]; then
  echo "cloudflare-url: $url/healthz returned $code, expected 200" >&2
  exit 1
fi

body=$(curl -s -m 15 "$url/") || body=""
if ! printf '%s' "$body" | grep -q 'id="token-input"'; then
  echo "cloudflare-url: $url/ does not hold the login card (placeholder page?)" >&2
  exit 1
fi
echo "cloudflare-url: $url healthy, login card present"
