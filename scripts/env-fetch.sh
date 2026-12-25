#!/usr/bin/env bash
# Downloads everything the pinned build environment (env/flake.nix) needs, so
# that scripts/env-build.sh can then build with no network at all.
#
# What "everything" is: all flake inputs, every input derivation of each
# liblogosdelivery variant (Nim compiler, zerokit rln, all Nim dependency
# sources), the dev shell (Rust toolchain, patchelf, ...) and the Cargo
# crates of probe-rs. Only the final variant libraries and the probe binaries
# are left for the offline build. Everything fetched is kept as GC roots under
# env/out/gcroots, so `nix-collect-garbage` does not drop it.
#
# Usage: scripts/env-fetch.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_DIR="$ROOT/env"
OUT="$ENV_DIR/out"
VARIANTS=(reference trace trace-patched)
export NIX_CONFIG="experimental-features = nix-command flakes"
export CARGO_HOME="$OUT/cargo-home"

mkdir -p "$OUT/gcroots" "$OUT/logs"

# The network here drops TLS connections now and then (seen with
# static.rust-lang.org and cache.nix.logos.co); nix keeps what it already
# fetched, so a plain retry resumes where it stopped.
retry() {
  local attempt
  for attempt in 1 2 3 4 5; do
    "$@" && return 0
    echo "attempt $attempt failed: $*" >&2
    sleep $((attempt * 5))
  done
  return 1
}

# Like retry, for nix commands, with their output appended to LOG. After a
# failure, fixed-output downloads that failed are fetched over IPv4 by
# env-ipv4-prefetch.py (hash-checked against the derivation): from this
# machine IPv6 to the Fastly CDN connects but drops TLS, and the fetchurl
# builder does not fall back to IPv4.
retry_nix() {
  local log="$1" attempt
  shift
  for attempt in 1 2 3 4 5; do
    "$@" >> "$log" 2>&1 && return 0
    echo "attempt $attempt failed: $* (log: $log)" >&2
    python3 -I "$ROOT/scripts/env-ipv4-prefetch.py" "$log" >&2 || true
    sleep $((attempt * 5))
  done
  return 1
}

# Fetches over IPv4, up front, every download nix would otherwise try (and on
# this machine fail) over IPv6 for the given installables.
prefetch_ipv4() {
  python3 -I "$ROOT/scripts/env-ipv4-prefetch.py" --planned "$@" >&2 || true
}
cd "$ENV_DIR"

# The flake's nixConfig (Logos binary caches) only applies for a trusted nix
# user; otherwise those parts are built from source, which is slower but
# needs no foreign binaries.

# Untracked files are invisible to a flake; say so instead of building stale.
if [ -n "$(git -C "$ROOT" status --porcelain --untracked-files=all -- env/flake.nix env/flake.lock env/patches)" ]; then
  echo "note: env/ has uncommitted changes; the flake sees only tracked or added files" >&2
fi

echo "==> flake inputs"
retry nix flake archive --json > "$OUT/flake-archive.json"

for variant in "${VARIANTS[@]}"; do
  echo "==> inputs of liblogosdelivery-$variant"
  drv="$(nix path-info --derivation ".#liblogosdelivery-$variant")"
  mapfile -t inputs < <(nix derivation show "$drv^*" 2>/dev/null \
    | python3 -c 'import json,sys
d=json.load(sys.stdin); d=d.get("derivations", d)
for v in d.values():
    for p in v["inputDrvs"]:
        print(p if p.startswith("/nix/store/") else "/nix/store/" + p)')
  # Each input derivation with all its outputs: substituted or built now,
  # while the network is there.
  prefetch_ipv4 "${inputs[@]/%/^*}"
  retry_nix "$OUT/logs/fetch-$variant.log" \
    nix build --print-build-logs --out-link "$OUT/gcroots/$variant-input" \
    "${inputs[@]/%/^*}"
done

echo "==> dev shell (Rust toolchain and build tools)"
prefetch_ipv4 .#devShells.x86_64-linux.default
retry_nix "$OUT/logs/fetch-devshell.log" \
  nix develop --print-build-logs --profile "$OUT/gcroots/devshell" -c true

echo "==> Cargo crates of probe-rs (into env/out/cargo-home, not ~/.cargo)"
# index.crates.io is on the same CDN as above, and Cargo cannot be told to
# use IPv4. If the network fetch fails, the crates and git checkouts are
# seeded from ~/.cargo instead: registry crates are verified against the
# Cargo.lock checksums and git dependencies are pinned by commit, so the
# copy cannot change what is built. `--offline` then checks it is complete.
cargo_fetch() {
  nix develop "$OUT/gcroots/devshell" -c \
    cargo fetch --locked "$@" --manifest-path "$ROOT/probe-rs/Cargo.toml"
}
if ! retry cargo_fetch; then
  echo "note: seeding $CARGO_HOME from ~/.cargo (network fetch failed)" >&2
  for sub in registry/index registry/cache git/db; do
    mkdir -p "$CARGO_HOME/$sub"
    cp -r --update=none "$HOME/.cargo/$sub/." "$CARGO_HOME/$sub/"
  done
  cargo_fetch --offline
fi

echo "==> logos-chat source for patched builds"
src="$(nix eval --raw .#pins.logosChatSrc)"
nix-store --add-root "$OUT/gcroots/logos-chat-src" --realise "$src" >/dev/null

echo "fetched; now: scripts/env-build.sh"
