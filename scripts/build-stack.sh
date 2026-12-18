#!/usr/bin/env bash
# Builds logosctl, chat_module and the runtime dependencies into tmp/stack.
# Revisions are pinned via environment variables so that "it worked yesterday"
# stays reproducible.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/tmp/stack"
LGX="$OUT/lgx"
mkdir -p "$OUT" "$LGX"

# Nix <= 2.29 misparses a nested input override that has no url of its own
# (logos-delivery-module overrides membership_allocation_client_module this way)
# and fails with "cannot find flake 'flake:membership_allocation_client_module'".
# On such a system, fall back to a newer Nix from nixpkgs.
NIX_BIN="$(command -v nix)"
nix_major_minor="$("$NIX_BIN" --version | sed -nE 's/.*\(Nix\) ([0-9]+)\.([0-9]+).*/\1 \2/p')"
if [ -n "$nix_major_minor" ]; then
  read -r nix_major nix_minor <<<"$nix_major_minor"
  if [ "$nix_major" -lt 2 ] || { [ "$nix_major" -eq 2 ] && [ "$nix_minor" -lt 30 ]; }; then
    echo "==> Nix $("$NIX_BIN" --version) is too old for nested flake-input overrides; using nixVersions.stable from nixpkgs"
    modern_nix="$("$NIX_BIN" --extra-experimental-features 'nix-command flakes' build --no-link --print-out-paths 'nixpkgs#nixVersions.stable' | tail -n1)"
    NIX_BIN="$modern_nix/bin/nix"
    echo "==> using $("$NIX_BIN" --version)"
  fi
fi

NIX=("$NIX_BIN" --extra-experimental-features "nix-command flakes" --accept-flake-config)

LOGOSCTL_REV="${LOGOSCTL_REV:-fb59b86edcf33548c3f73c55cce20921919f281c}"
CHAT_MODULE_REV="${CHAT_MODULE_REV:-164f51092824ae5a3b06a6496b199cbeae7a13d1}"

echo "==> logosctl ($LOGOSCTL_REV)"
"${NIX[@]}" build "github:logos-co/logos-logoscore-cli/$LOGOSCTL_REV#ctl" --out-link "$OUT/logos"

for item in \
  "lgx:$CHAT_MODULE_REV:chat_module" \
  "delivery_module-lgx:$CHAT_MODULE_REV:delivery_module" \
  "rln_module-lgx:$CHAT_MODULE_REV:rln_module" \
  "rln_lez_module-lgx:$CHAT_MODULE_REV:rln_lez_module" \
  "membership_allocation_client_module-lgx:$CHAT_MODULE_REV:membership_allocation_client_module"
do
  IFS=: read -r attr rev name <<<"$item"
  echo "==> $name ($attr @ $rev)"
  "${NIX[@]}" build "github:logos-co/logos-chat-module/$rev#$attr" --out-link "$OUT/$name"
  find -L "$OUT/$name" -maxdepth 2 -name '*.lgx' -exec cp -f {} "$LGX/" \;
done

ls -1 "$LGX"
