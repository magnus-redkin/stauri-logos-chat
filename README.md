# stauri-logos-chat

Тестовое приложение для chat-first чатов Logos (`logos-chat-module` /
`libchat`). Отдельный репозиторий: Stauri будет использовать тот же модуль,
поэтому здесь сначала прорабатывается механика и формат, а потом результат
переносится в адаптер Stauri.

## Что выяснено о модуле

- `logos-co/logos-chat-module` — модуль на Rust (не Nim), обёртка над
  `logos-messaging/logos-chat` (libchat); контракт — LIDL
  `rust-lib/chat_module.lidl`, загружается хостом `liblogos_core`/`logoscore`
  как `cdylib`.
- Зависит от `delivery_module` и его RLN-цепочки
  (`rln_module`, `rln_lez_module`, `membership_allocation_client_module`).
- В контракте только `direct` и `group`; каналов, сообществ, ролей и прав
  доступа нет.
- Content topic: `/logos-chat/1/<delivery_address>/proto`.
- Протоколы: `DirectV1`, `GroupV3` (MLS), protobuf-схемы в
  `logos-messaging/chat_proto` (`EnvelopeV1`, `DoubleRatchet`,
  `InboxHandshakeV1` и др.).
- Сборка — через Nix (`nix build .#lgx`), для простого `cargo build` нужен
  `nix run .#generate`; в `metadata.json` зафиксирован Rust 1.95.0.
- В текущей ревизии `LIBCHAT_PERSISTENCE_ENABLED = false`: диалоги прошлой
  сессии читаются как `history_only` и в них нельзя писать, пока участника
  не пригласят заново.

Подробности и план перехода — в `stauri-app/docs/ru/logos_migration.md`.

## План

1. Собрать `logosctl`, `chat_module` и зависимости через Nix.
2. Запустить два изолированных экземпляра (`--config-dir alice/bob`).
3. Проверить 1:1 и группу: `init`, `get_address`, `create_conversation`,
   `send_message`, приём, перезапуск, история.
4. Захватить образцы сообщений нового формата для будущего распознавания в
   Stauri.
5. Проверить совместимость с Basecamp/Chat и измерить потребление ресурсов.

## Статус

Локальный скелет; удалённый репозиторий на GitHub ещё не создан.
# stauri-logos-chat
