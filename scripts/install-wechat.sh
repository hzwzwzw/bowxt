#!/usr/bin/env bash
set -euo pipefail

wechat_url=${WECHAT_URL:-${1:-}}
wechat_sha256=${WECHAT_SHA256:-${2:-}}
wechat_version=${WECHAT_VERSION:-${3:-}}

[[ -n "$wechat_url" && -n "$wechat_sha256" && -n "$wechat_version" ]] || {
  echo "usage: WECHAT_URL=... WECHAT_SHA256=... WECHAT_VERSION=... $0" >&2
  exit 2
}
[[ $(id -u) -eq 0 ]] || { echo "install-wechat.sh must run as root" >&2; exit 1; }

[[ "$wechat_url" == https://* && "$wechat_sha256" =~ ^[[:xdigit:]]{64}$ ]] || {
  echo "WeChat requires an HTTPS URL and an explicit 64-character SHA-256 pin" >&2
  exit 2
}
package_dir=$(mktemp -d /tmp/bowxt-wechat-install-XXXXXX)
package=$package_dir/wechat.deb
trap 'rm -f -- "$package"; rmdir -- "$package_dir"' EXIT
curl --proto '=https' --proto-redir '=https' --fail --location --retry 3 \
  --connect-timeout 20 --max-time 600 --output "$package" "$wechat_url"
actual_sha256=$(sha256sum "$package" | cut -d' ' -f1)
if [[ "$actual_sha256" != "${wechat_sha256,,}" ]]; then
  echo "WeChat SHA-256 mismatch; refusing installation (expected $wechat_sha256, got $actual_sha256)." >&2
  echo "The download URL may now serve a different release. Use the pinned version archive; do not bypass verification." >&2
  exit 1
fi
package_version=$(dpkg-deb -f "$package" Version)
if [[ "$package_version" != "$wechat_version" ]]; then
  echo "WeChat package version mismatch; refusing installation (expected $wechat_version, got $package_version)." >&2
  exit 1
fi
apt-get install -y --no-install-recommends "$package"
test "$(dpkg-query -W -f='${Version}' wechat)" = "$wechat_version"
