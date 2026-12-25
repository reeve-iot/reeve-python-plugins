#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: tools/sdk-packages.sh <output directory>" >&2
  exit 2
fi

commit=e242dcc35541badca77c8d764bc5956d0ec74105
version=1.15.0

mkdir -p "$1"
out="$(cd "$1" && pwd)"
sdk="$out/reeve-sdk"

git init --quiet "$sdk"
git -C "$sdk" fetch --quiet --depth 1 https://github.com/reeve-iot/reeve-sdk "$commit"
git -C "$sdk" checkout --quiet --detach FETCH_HEAD

"$sdk/languages/python/build-launcher.sh" "$sdk/languages/python/dev/reeve_plugin_dev/launcher"
uv build --quiet --wheel --out-dir "$out" "$sdk/languages/python/dev"
dotnet pack "$sdk/src/Reeve.PluginDev" -c Release -p:Version="$version" -o "$out"
