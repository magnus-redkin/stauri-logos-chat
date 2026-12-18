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
- `probe.py`—standard-library Python 3 CLI that drives isolated `logosctl`
  daemons (`alice`, `bob`, `carol`). Commands:
  - `roundtrip`—1:1 exchange between `alice` and `bob`;
  - `group`—three-member group conversation (`alice` creates, invites `bob`
    and `carol`, then messages fan out);
  - `restart`—stops and restarts all daemons, checks that history survives
    and that conversations become `history_only`;
  - `resources`—samples process RSS and CPU from `/proc` while idle and
    during an active 1:1 exchange;
  - `samples`—dumps the module's JSON responses into `samples/`.
- `samples/`—captured module responses and reports:
  - `module-responses.json`—conversations, messages, group rosters and
    `get_debug_data` for every profile;
  - `restart-history.json`—state before/after restart plus rejected sends and
    invites;
  - `resources.json`—idle and active resource measurements.

## Plan

1. ~~Build `logosctl`, `chat_module` and dependencies via Nix.~~ Done.
2. ~~Run isolated instances (`--config-dir alice/bob/carol`).~~ Done.
3. ~~Check 1:1: `init`, `get_address`, `create_conversation`,
   `send_message`, receiving.~~ Done.
4. ~~Check group chat: `create_group_conversation`, `add_group_members`,
   rosters, sender attribution.~~ Done.
5. ~~Check restart and history.~~ Done.
6. ~~Capture new-format message samples for format detection in Stauri.~~ Done.
7. ~~Measure resource consumption.~~ Done.
8. Check compatibility with Basecamp/Chat.

## Status

- `python3 probe.py roundtrip` passes: both isolated daemons come up, the
  invitation reaches the peer, and messages are delivered in both directions.
- `python3 probe.py group` passes with three members: `alice` creates
  `Stauri Test Group` (`GroupV3`), invites `bob`, then `bob` invites `carol`.
  Each add lands a little over two minutes later (MLS commit delay). All three
  see the same `convo_id`, shared name/description and a complete roster;
  messages from all three arrive with the right `sender`; `get_debug_data`
  agrees on `epoch=2`, the same `epoch_fingerprint`, and `sync=synced`.
- `python3 probe.py restart` passes: after a restart every conversation comes
  back with `history_only: true`, the same protocol and an identical message
  list. `send_message` and `add_group_members` fail with
  `conversation is from a previous session and kept for its history only`.
- Protocol naming quirk: for a direct conversation the initiator reports
  `DirectV1` while the peer reports `GroupV1`; a group reports `GroupV3` on
  every member.
- Resource measurement per daemon (all module processes included, ~11
  processes): about 411–418 MB RSS idle and active. The largest processes are
  `delivery_module` (~100–105 MB), `chat_module` (~43–45 MB) and
  `package_manager` (~51 MB). During an active exchange (5 messages each
  way), average CPU is ~6–12% per daemon; the idle window right after the
  group run was still noisy on `bob`/`carol` (delivery churn) and should not
  be read as a stable baseline.
- `delivery_state` often reports `offline` after an initial `online`, and the
  log shows `waku metadata: Stream Reset!`, but messages still get delivered.
- Not tested yet: compatibility with Basecamp/Chat, inviting a
  `history_only` conversation back from a live member, long-running
  stability.
