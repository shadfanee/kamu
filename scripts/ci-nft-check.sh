#!/usr/bin/env bash
# CI only: render the example config and check the nftables rules parse.
# Needs root (run under sudo on a throwaway runner). Creates the example users.
set -euo pipefail
for u in llm agent alice web files term; do id "$u" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$u"; done
out=$(mktemp)
uv run python -c "
from kamu.config.load import load_config
from kamu.render import render_bundle
cfg = load_config('examples/kamu.example.toml')
print(next(f.content for f in render_bundle(cfg) if f.kind == 'nftables'))
" >"$out"
nft -c -f "$out"
uv run python -c "
import tomllib
from kamu.config.schema import KamuConfig
from kamu.render import render_bundle
data = tomllib.load(open('examples/kamu.example.toml', 'rb'))
data['web'] |= {'search_provider': 'searxng', 'searxng_address': '127.0.0.80:8888'}
print(next(f.content for f in render_bundle(KamuConfig.model_validate(data)) if f.kind == 'nftables'))
" >"$out"
grep -q 'ip daddr 127.0.0.80 tcp dport 8888 accept' "$out"
nft -c -f "$out"
echo "nftables rules parse"
