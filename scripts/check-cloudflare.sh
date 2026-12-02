#!/usr/bin/env bash
# Advisory check: are the Cloudflare deploy credentials in the environment?
# Reads env only. No wrangler call, no network. Exit 0 always; exit 1 only
# when COVEN_CF_STRICT=1 and something is missing.
missing=()
[ -n "${CLOUDFLARE_API_TOKEN:-}" ] || missing+=("CLOUDFLARE_API_TOKEN")
[ -n "${CLOUDFLARE_ACCOUNT_ID:-}" ] || missing+=("CLOUDFLARE_ACCOUNT_ID")

if [ "${#missing[@]}" -eq 0 ]; then
  echo "cloudflare: CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID are set"
  exit 0
fi

echo "cloudflare: missing from the environment: ${missing[*]}"
echo "cloudflare: 'wrangler login' is another valid way to authenticate"
[ "${COVEN_CF_STRICT:-}" = "1" ] && exit 1
exit 0
