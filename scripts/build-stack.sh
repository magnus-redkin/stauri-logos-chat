#!/usr/bin/env bash
# Собирает logosctl, chat_module и runtime-зависимости в tmp/stack.
# Ревизии фиксируем переменными окружения, чтобы «вчера работало» было воспроизводимо.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/tmp/stack"
LGX="$OUT/lgx"
mkdir -p "$OUT" "$LGX"

NIX=(nix --extra-experimental-features "nix-command flakes")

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
  find "$OUT/$name" -maxdepth 2 -name '*.lgx' -exec cp -f {} "$LGX/" \;
done

ls -1 "$LGX"
