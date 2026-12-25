#!/usr/bin/env bash
# Builds the pinned environment offline (after scripts/env-fetch.sh) and
# writes a manifest of what was built, so every probe run can say exactly
# which code produced its logs.
#
# Builds, each into env/out/<build>/:
#   reference  liblogosdelivery as logos-chat 25f062a ships it (logs compiled
#              out above FATAL) + probe-rs from the pinned logos-chat. Its
#              logos.test preset carries the old node keys, so it cannot join
#              the live fleet (see env/patches/logos-delivery/0001);
#   trace      TRACE compiled in + env/patches/logos-delivery/*.patch, stock
#              logos-chat: full logs and usable on the live network;
#   edge       the same library as `trace`, and probe-rs from logos-chat with
#              env/patches/logos-chat/*.patch and the `p2p-mode` feature
#              (PROBE_P2P_MODE, PROBE_DATA_DIR, PROBE_P2P_OPTIONS).
# Each build dir gets manifest.json and env.sh; `source env/out/trace/env.sh`
# then makes probe_rs.py use that build.
#
# The build runs with --offline and no substituters: anything missing is an
# error, not a silent download. Set ENV_BUILD_ONLINE=1 to allow the network.
#
# Usage: scripts/env-build.sh [reference|trace|edge ...]   (default: all)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_DIR="$ROOT/env"
OUT="$ENV_DIR/out"
export NIX_CONFIG="experimental-features = nix-command flakes"
export CARGO_HOME="$OUT/cargo-home"
BUILDS=("$@")
[ ${#BUILDS[@]} -eq 0 ] && BUILDS=(reference trace edge)

NIX_OFFLINE=(--offline --option substituters "")
CARGO_OFFLINE=(--offline)
if [ "${ENV_BUILD_ONLINE:-0}" = 1 ]; then
  NIX_OFFLINE=()
  CARGO_OFFLINE=()
fi

[ -e "$OUT/gcroots/devshell" ] || { echo "run scripts/env-fetch.sh first" >&2; exit 1; }
mkdir -p "$OUT/logs"
cd "$ENV_DIR"

in_shell() { nix develop "${NIX_OFFLINE[@]}" "$OUT/gcroots/devshell" -c "$@"; }

sha() { sha256sum "$1" | cut -d' ' -f1; }

# patch file -> sha256, as a JSON object
patches_json() {
  python3 - "$@" <<'EOF'
import hashlib, json, sys
print(json.dumps({p.rsplit("/", 1)[-1]: hashlib.sha256(open(p, "rb").read()).hexdigest()
                  for p in sys.argv[1:]}))
EOF
}

build_library() {
  local variant="$1" link="$2"
  echo "==> liblogosdelivery-$variant"
  nix build "${NIX_OFFLINE[@]}" --print-build-logs --out-link "$link" \
    ".#liblogosdelivery-$variant" > "$OUT/logs/nix-$variant.log" 2>&1 || {
      tail -n 30 "$OUT/logs/nix-$variant.log" >&2
      exit 1
    }
}

for build in "${BUILDS[@]}"; do
  case "$build" in
    reference) variant=reference; chat_patched=0 ;;
    trace)     variant=trace-patched; chat_patched=0 ;;
    edge)      variant=trace-patched; chat_patched=1 ;;
    *) echo "unknown build: $build" >&2; exit 2 ;;
  esac
  dir="$OUT/$build"
  mkdir -p "$dir"
  build_library "$variant" "$dir/lib"
  libdir="$(readlink -f "$dir/lib")/lib"
  lib="$libdir/liblogosdelivery.so"

  # probe-rs: plain from the repository, or a copy whose logos-chat crates are
  # replaced by the patched source (the copy keeps probe-rs/Cargo.lock clean).
  features=()
  manifest_dir="$ROOT/probe-rs"
  chat_src="$(nix eval "${NIX_OFFLINE[@]}" --raw .#pins.logosChatSrc)"
  if [ "$chat_patched" = 1 ]; then
    echo "==> patched logos-chat"
    rm -rf "$dir/src"
    mkdir -p "$dir/src"
    cp -r --no-preserve=mode "$chat_src" "$dir/src/logos-chat"
    for p in "$ENV_DIR"/patches/logos-chat/*.patch; do
      [ -e "$p" ] || continue
      patch -d "$dir/src/logos-chat" -p1 --quiet < "$p"
    done
    cp -r "$ROOT/probe-rs/Cargo.toml" "$ROOT/probe-rs/Cargo.lock" "$ROOT/probe-rs/src" "$dir/src/"
    mkdir -p "$dir/src/probe-rs"
    mv "$dir/src/Cargo.toml" "$dir/src/Cargo.lock" "$dir/src/src" "$dir/src/probe-rs/"
    cat >> "$dir/src/probe-rs/Cargo.toml" <<EOF

[patch."https://github.com/logos-messaging/logos-chat"]
logos-chat = { path = "../logos-chat/crates/logos-chat" }
message-store = { path = "../logos-chat/extensions/message-store" }
EOF
    manifest_dir="$dir/src/probe-rs"
    features=(--features p2p-mode)
  fi

  echo "==> probe-rs ($build)"
  locked=(--locked)
  [ "$chat_patched" = 1 ] && locked=()
  LOGOS_DELIVERY_LIB_DIR="$libdir" CARGO_TARGET_DIR="$dir/target" in_shell \
    cargo build --release "${CARGO_OFFLINE[@]}" "${locked[@]}" "${features[@]}" \
      --manifest-path "$manifest_dir/Cargo.toml" > "$OUT/logs/cargo-$build.log" 2>&1 || {
      tail -n 30 "$OUT/logs/cargo-$build.log" >&2
      exit 1
    }
  bin="$dir/target/release/probe-rs"

  echo "==> manifest ($build)"
  # the library stamps its version several times; one line may hold more
  lib_version="$(strings "$lib" | grep -oE 'v[0-9]+\.[0-9]+\.[0-9]+-g[0-9a-f]+' | head -n1)"
  delivery_patches=("$ENV_DIR"/patches/logos-delivery/*.patch)
  chat_patches=()
  [ "$chat_patched" = 1 ] && chat_patches=("$ENV_DIR"/patches/logos-chat/*.patch)
  [ -e "${delivery_patches[0]}" ] || delivery_patches=()
  [ "$variant" = trace-patched ] || delivery_patches=()
  level=TRACE
  [ "$variant" = reference ] && level=FATAL
  # Values go to Python through the environment, never pasted into its code.
  M_BUILD="$build" \
  M_BUILT_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  M_PINS="$(nix eval "${NIX_OFFLINE[@]}" --json .#pins)" \
  M_REPO_REV="$(git -C "$ROOT" rev-parse HEAD)" \
  M_REPO_DIRTY="$(git -C "$ROOT" status --porcelain -- probe-rs env scripts | wc -l)" \
  M_VARIANT="liblogosdelivery-$variant" \
  M_DRV="$(nix path-info "${NIX_OFFLINE[@]}" --derivation ".#liblogosdelivery-$variant")" \
  M_LIB="$lib" M_LIB_SHA="$(sha "$lib")" M_LIB_VERSION="${lib_version:-unknown}" \
  M_LEVEL="$level" \
  M_DELIVERY_PATCHES="$(patches_json "${delivery_patches[@]}")" \
  M_BIN="$bin" M_BIN_SHA="$(sha "$bin")" \
  M_LINKS="$(readelf -d "$bin" | sed -nE 's/.*\(NEEDED\).*\[(.*liblogosdelivery[^]]*)\].*/\1/p')" \
  M_FEATURES="$( [ "$chat_patched" = 1 ] && echo p2p-mode || true)" \
  M_CHAT_PATCHES="$(patches_json "${chat_patches[@]}")" \
  M_TOOLCHAIN="$(in_shell rustc --version)" \
  python3 - "$dir/manifest.json" <<'EOF'
import json, os, sys
e = os.environ
pins = json.loads(e["M_PINS"])
pins.pop("logosChatSrc", None)
manifest = {
    "build": e["M_BUILD"],
    "built_at": e["M_BUILT_AT"],
    "pins": pins,
    "stauri_logos_chat": {"commit": e["M_REPO_REV"],
                          "dirty_files_in_probe_rs_env_scripts": int(e["M_REPO_DIRTY"])},
    "library": {
        "variant": e["M_VARIANT"],
        "derivation": e["M_DRV"],
        "path": e["M_LIB"],
        "sha256": e["M_LIB_SHA"],
        "version": e["M_LIB_VERSION"],
        "chronicles_log_level_compiled": e["M_LEVEL"],
        "chronicles_runtime_filtering": True,
        "patches": json.loads(e["M_DELIVERY_PATCHES"]),
    },
    "probe_rs": {
        "path": e["M_BIN"],
        "sha256": e["M_BIN_SHA"],
        "links": e["M_LINKS"],
        "features": e["M_FEATURES"],
        "logos_chat_patches": json.loads(e["M_CHAT_PATCHES"]),
        "toolchain": e["M_TOOLCHAIN"],
    },
}
with open(sys.argv[1], "w") as f:
    json.dump(manifest, f, indent=2)
EOF
  cat > "$dir/env.sh" <<EOF
# Source this to make probe_rs.py use the '$build' build.
export PROBE_RS_BIN="$bin"
export LOGOS_DELIVERY_LIB_DIR="$libdir"
export PROBE_BUILD="$build"
export PROBE_BUILD_MANIFEST="$dir/manifest.json"
EOF
  echo "    library $lib_version ($level), probe-rs $(sha "$bin" | cut -c1-12)"
done

echo "done; e.g.: source env/out/trace/env.sh && PROBE_LOG_LEVEL=DEBUG python3 probe_rs.py roundtrip"
