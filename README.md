# stauri-logos-chat

Test application for chat-first Logos chats (`logos-chat-module` /
`libchat`). This is a separate repository: Stauri will use the same module, so
the mechanics and message format are worked out here first and then ported
into the Stauri adapter.

## What we know about the module

- `logos-co/logos-chat-module` is a Rust module (not Nim), a wrapper around
  `logos-messaging/logos-chat` (libchat); its contract is the LIDL file
  `rust-lib/chat_module.lidl`, loaded as a `cdylib` by the
  `liblogos_core`/`logoscore` host.
- It depends on `delivery_module` and its RLN chain (`rln_module`,
  `rln_lez_module`, `membership_allocation_client_module`).
- The contract only has `direct` and `group`; there are no channels,
  communities, roles or access control.
- Content topic: `/logos-chat/1/<delivery_address>/proto`.
- Protocols: `DirectV1`, `GroupV3` (MLS); protobuf schemas live in
  `logos-messaging/chat_proto` (`EnvelopeV1`, `DoubleRatchet`,
  `InboxHandshakeV1`, etc.).
- Building goes through Nix (`nix build .#lgx`); a bare `cargo build` first
  needs `nix run .#generate`. `metadata.json` pins Rust 1.95.0.
- In the current revision `LIBCHAT_PERSISTENCE_ENABLED = false`: dialogs
  from a previous session are read as `history_only` and cannot be posted to
  until the member is invited again.

Detailed notes and the migration plan are in `stauri-app/docs/en/logos_migration.md`
(English) and `stauri-app/docs/ru/logos_migration.md` (Russian).

## Layout

- `scripts/build-stack.sh`—builds `logosctl`, `chat_module`,
  `delivery_module`, `rln_module`, `rln_lez_module` and
  `membership_allocation_client_module` from pinned revisions into `tmp/stack/`.
  If the system Nix is older than 2.30, the script falls back to
  `nixVersions.stable` from nixpkgs: Nix 2.24 mishandles the nested
  flake-input override used by `logos-delivery-module`.
- `probe.py`—standard-library Python 3 CLI that drives two isolated
  `logosctl` daemons (`alice`, `bob`); `python3 probe.py roundtrip` runs a 1:1
  scenario.

## Plan

1. ~~Build `logosctl`, `chat_module` and dependencies via Nix.~~ Done.
2. ~~Run two isolated instances (`--config-dir alice/bob`).~~ Done.
3. ~~Check 1:1: `init`, `get_address`, `create_conversation`,
   `send_message`, receiving.~~ Done.
4. Check group chat, restart and history, and capture new-format message
   samples for format detection in Stauri.
5. Check compatibility with Basecamp/Chat and measure resource consumption.

## Status

- The stack builds and `python3 probe.py roundtrip` passes: both isolated
  daemons come up, the invitation reaches the peer, and messages are delivered
  in both directions.
- `delivery_state` reports `offline` after an initial `online`, and the log
  shows `waku metadata: Stream Reset!`, but messages still get delivered.
- Group chat, restart/history and Basecamp/Chat compatibility are not tested
  yet.
