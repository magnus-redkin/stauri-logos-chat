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
- `probe-rs/`—Rust probe that embeds `logos-chat` directly in the process
  (`logos_chat::open`), without `logoscore`, `chat_module` or Qt, the way
  Stauri would use it. One process is one profile; commands come on stdin as
  JSON lines. `probe_rs.py` drives it (`roundtrip`, `group`, `restart`,
  `persist`, `resources`). Persistence lives in `app.db` next to libchat's
  `chat.db`: message bodies through `message-store` from the same
  `logos-chat` revision (`message_store_*` tables, `chat_id` = `convo_id` for
  now) and the probe's own `app_conversations` table (class, protocol, group
  title and description, members, created/last-activity time). The `history
  CONVO [LIMIT]` and `conversations` commands read it back; `conversations`
  adds `live`, whether libchat still knows the conversation in this process.
  Build it with
  `LOGOS_DELIVERY_LIB_DIR=$PWD/tmp/delivery-lib cargo build --release`; that
  directory needs `liblogosdelivery.so`. Until 2026-12-25 it was a symlink
  to the copy in `delivery_module`'s directory of the `logosctl` stack,
  which is `v0.41.0-g686d3b`—**not** the `logos-delivery` revision
  `logos-chat` `25f062a` pins (`991d9dff`, `v0.39.1`). Prefer the builds
  from the pinned environment below; `probe-rs` prints the version of the
  library it loaded in `ready` and as the first line of its log.
- `probe_compat.py`—compatibility probe between the embedded client and the
  official module: starts a `logosctl` daemon with `chat_module` and a
  `probe-rs` client on the same preset (`--preset logos.dev` by default,
  `logos.test` also works), then checks direct and group conversations in both
  directions. `--only` selects steps
  (`direct-rs2mod,direct-mod2rs,group-rs2mod,group-mod2rs`).
- `samples/`—captured module responses and reports:
  - `module-responses.json`—conversations, messages, group rosters and
    `get_debug_data` for every profile;
  - `restart-history.json`—state before/after restart plus rejected sends and
    invites;
  - `resources.json`—idle and active resource measurements.
  - `resources-rs.json`—the same measurement for the embedded Rust probe.

## Build environment (`env/`)

Every result in this repository must say which code produced it, so the
library and the probe are built from one pin: `logos-chat` `25f062a`. Its
`flake.lock` fixes `logos-delivery` (`991d9dff`, `v0.39.1`), nixpkgs and
rust-overlay; `env/flake.nix` reuses them, so nothing drifts.

```bash
scripts/env-fetch.sh            # with network: all inputs, toolchain, crates
scripts/env-build.sh            # offline, no substituters; or: trace edge
source env/out/trace/env.sh     # select a build for probe_rs.py
PROBE_LOG_LEVEL=DEBUG python3 probe_rs.py roundtrip --pause 3
```

Builds (each in `env/out/<build>/` with `manifest.json` and `env.sh`):

| Build | `liblogosdelivery` | `probe-rs` |
|---|---|---|
| `reference` | as `logos-chat` ships it: logs compiled out above `FATAL` | pinned `logos-chat` |
| `trace` | `TRACE` + `env/patches/logos-delivery/*.patch` | pinned `logos-chat` |
| `edge` | the same library as `trace` | `logos-chat` + `env/patches/logos-chat/*.patch`, feature `p2p-mode` |

`env/patches/logos-delivery/0001-logos-test-preset-current-fleet.patch` is
needed to reach the live `logos.test` fleet at all. `logos-delivery`
`991d9dff`, the revision `logos-chat` `25f062a` pins, still names the previous
peer IDs and mix keys for the six test nodes; the fleet now presents the ones
in the `0.41.0` preset. Without the patch every entry node fails with
`Noise handshake, peer id don't match!` and the node has no relay peers, so
`reference` (and the unpatched `liblogosdelivery-trace` package) cannot join
the network today. `trace` and `edge` have the patch. Keys rotate; if the
mismatch comes back, take the current `LogosTestConf` from
`logos-delivery/logos_delivery/waku/factory/networks_config.nim`.

`scripts/env-fetch.sh` is defensive about this machine's network: IPv6 to the
Fastly CDN connects but drops TLS, so `scripts/env-ipv4-prefetch.py` fetches
the files `nix build --dry-run` says it would build over IPv4 first (each
checked against the derivation's sha256), and the Cargo crates, whose
`index.crates.io` is on the same CDN, are seeded from `~/.cargo` when the
network fetch fails (`Cargo.lock` checksums and pinned git commits decide what
is accepted; `--offline` then verifies completeness). Both run only after nix
fails, nothing is taken on trust.

Logging has two levels. The **compile-time** level (`chroniclesLogLevel`)
removes everything below it from the binary—`logos-chat` builds with
`FATAL`, so its library can never print debug logs. The **runtime** level
(`PROBE_LOG_LEVEL`) filters what is compiled in. To log something the
library does not, add a patch to `env/patches/logos-delivery/` (it must be
`git add`ed to be visible to the flake) and rebuild `edge`.

What a run records:

- `manifest.json`: pins, derivation, library path, sha256 and version
  string, compiled log level, patches with their sha256, probe-rs sha256,
  features, toolchain;
- per profile, `build-manifest.json` (a copy), a first log line
  `==== probe_rs.py run {...}` with the build and every `PROBE_*` setting,
  and `events.jsonl` — every event the chat layer handed the probe
  (`conversation_started`, `message_received`, `message_acked`, …) with the
  local time it arrived, in the order they came;
- `probe-rs` itself then logs `probe-rs: library_version=… mode=…
  preset=… log_level=…`.

`roundtrip` takes `--pause SEC` (between joining the conversation and the
first message) and `--wait SEC` (per message/event, default 180).

Settings: `PROBE_LOG_LEVEL` (library, runtime), `PROBE_TRACE` (Rust side:
`info`, `debug`), and with the `edge` build `PROBE_P2P_MODE` (`Core`/`Edge`),
`PROBE_DATA_DIR` and `PROBE_P2P_OPTIONS` (`key=value,…` passed to
`DeliveryConfig::option`, e.g. `mix=false`). `PROBE_P2P_MODE_ALICE=Edge` and
similar set one profile only.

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
8. ~~Check compatibility with Basecamp/Chat.~~ Done.
9. ~~Store messages with `message-store` and keep conversations in the
   probe's own table.~~ Done.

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
- Not tested yet: inviting a `history_only` conversation back from a live
  member, long-running stability.

### Embedded Rust probe (`probe-rs`)

- `python3 probe_rs.py roundtrip` (alice, bob) and `group` (alice, bob, carol)
  pass: the same exchanges as the module probe, through
  `logos_chat::open`. Direct messages round-trip in seconds; adding a member
  still takes about two minutes (MLS commit delay); rosters converge on three
  members and all three directions deliver.
- **Resources:** one embedded process is ~97–98 MB RSS idle and ~100 MB under
  load (5 direct messages each way), 6–15% average CPU while active. The
  `logoscore` stack was ~411–418 MB per daemon spread over ~11 processes. The
  embedded node still runs in `Core` mode: `P2pConfig` from
  `embedded-logos-delivery` exposes only `preset`, `port` and `log_level`, so
  `DeliveryConfig::mode("Edge")` is not reachable through `logos_chat::open`.
- **Restart:** `IdentityMode::LoadOrCreate` keeps the address and installation
  across restarts, but conversations do not come back usable in this
  revision. In the library, `save_conversation` is called only for a
  `GroupV1` join, and `load_convo` knows only `GroupV1`; a creator's direct
  conversation is not stored at all. After a restart the joining side lists
  its conversations with `can_send: false` and `convo_type` fails, i.e. the
  same read-only state the module calls `history_only`. Message content is
  not stored by `libchat` at all: the application records it with
  `message-store`. Upstream `main` still has the same limitation.
- **Persistence (own layer):** `python3 probe_rs.py persist` passes. Before a
  restart `alice` and `bob` exchange direct messages both ways and `alice`
  creates a group; after the restart the stored layer returns the same
  messages (direction, sender account, `message_id`, order), the same
  conversation rows (direct with both members, `DirectV1`/`GroupV1`; the
  group with title, description, `GroupV3` and its members) and the same
  `created_at_ms`/`last_activity_ms`. What libchat restores differs: on
  `alice` the invited direct conversation is still live (`GroupV1`,
  `can_send: false`), while `bob`'s created direct conversation and the
  `GroupV3` group are gone (`live: false`). Message bodies come from
  `message-store` (`message_store_messages`), the conversation metadata from
  `app_conversations` in the same `app.db`. The `delivered` flag is set on
  `MessageDelivered`; no delivery events arrived in the devnet run, so the
  flag is covered by the probe's `cargo test` unit tests. When `logos-chat`
  fixes persistence, the conversation layer will be adjusted to it.
- **Where files go:** the embedded node creates `data/messaging.db` relative
  to the process's current working directory, not under the chat database
  path; `probe_rs.py` starts each profile with its directory as `cwd`. Stauri
  will need to control that path (or an upstream option for it).

### Compatibility with `chat_module` (Basecamp Chat backend)

- `python3 probe_compat.py` runs the embedded client (`probe-rs`, linked
  against `logos-chat` `25f062a`) against the official `chat_module` 0.4.1
  daemon on the same preset and account registry. Both full runs (2026-12-24)
  pass on `logos.dev` and `logos.test`: a direct conversation created from
  either side, messages in both directions with the right `sender`, and a
  group created from either side (`GroupV3`; the module processes
  `V3 WelcomeMessage` about two minutes later, the MLS commit delay; rosters
  converge on `{embedded, module}`; messages flow both ways with the right
  `sender`).
- The devnet delivery nodes are lossy from some hosts, and both sides show
  it: the embedded node's debug log drops `relayCount` from 6 to 0 within
  seconds of connecting and logs `No mesh peer for the given pubsub topic`
  and lightpush `dial_failure: ... is not accessible`; the module's chat log
  flaps `delivery is online`/`offline` the same way. A publish then fails
  with `Unable to send within the delivery window` on whichever side is
  disconnected. `probe_compat.py` retries message sends (new text per
  attempt) and group invitations (new group per attempt); the `logos.test`
  run needed send retries, the final `logos.dev` run passed every step on the
  first attempt, while earlier `logos.dev` runs lost the embedded group invite
  at the 120 s finalize.
- Upstream finding: the `libchat` GroupV3 deferred commit
  (`COMMIT_FINALIZE_TIMEOUT = 120 s`) is effectively single-shot—if the
  publish at finalize fails, the invite is lost and the group has to be
  created again; `chat_module` retries a send that failed with `NotPropagated`.
  This belongs with the persistence/`history_only` findings in the list of
  fixes to request from `logos-chat`.
