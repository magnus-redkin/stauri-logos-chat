//! Rust probe for `logos-chat` embedded in-process (no `logoscore`, no Qt).
//!
//! One process is one profile: it opens a client with `logos_chat::open`,
//! records its own address and events, and answers line commands on stdin.
//! Output is JSON lines: `{"type":"ready",...}`, `{"type":"result",...}`,
//! `{"type":"event",...}`, `{"type":"error",...}`.
//!
//! Usage: `probe-rs --dir DIR [--ephemeral] [--preset logos.test]`.
//! Commands: `addr`, `direct ADDR`, `group NAME DESC`, `add CONVO ADDR`,
//! `send CONVO TEXT`, `list`, `members CONVO`, `meta CONVO`, `type CONVO`,
//! `sync CONVO`, `can_send CONVO`, `quit`.

use std::io::{BufRead, Write};
use std::path::PathBuf;
use std::thread;
use std::time::Duration;

use logos_chat::{DbKey, Event, GroupMetadata, LogosConfig, P2pConfig, open};
use tracing_subscriber::filter::LevelFilter;
use serde_json::{Value, json};

/// The probe's throwaway database key. A real client derives the 32 bytes from
/// the OS keychain or a password prompt, never from a constant.
const PROBE_DB_KEY: [u8; 32] = *b"probe-rs throwaway db key!!!!!!!";

fn main() {
    // Optional chat-library tracing on stderr; stderr goes to the probe log.
    if let Ok(directive) = std::env::var("PROBE_TRACE") {
        let level = directive.parse().unwrap_or(LevelFilter::DEBUG);
        let _ = tracing_subscriber::fmt()
            .with_max_level(level)
            .with_writer(std::io::stderr)
            .with_ansi(false)
            .try_init();
    }

    let mut dir: Option<PathBuf> = None;
    let mut ephemeral = false;
    let mut preset = "logos.test".to_string();
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--dir" => dir = args.next().map(PathBuf::from),
            "--ephemeral" => ephemeral = true,
            "--preset" => {
                if let Some(value) = args.next() {
                    preset = value;
                }
            }
            "--help" | "-h" => {
                eprintln!(
                    "usage: probe-rs --dir DIR [--ephemeral] [--preset logos.test]"
                );
                return;
            }
            other => {
                eprintln!("unknown argument: {other}");
                std::process::exit(2);
            }
        }
    }

    let dir = dir.unwrap_or_else(|| PathBuf::from("probe-state"));
    if let Err(error) = std::fs::create_dir_all(&dir) {
        eprintln!("cannot create {}: {error}", dir.display());
        std::process::exit(2);
    }
    let db_path = dir.join("chat.db");

    let mut config = LogosConfig::new(
        db_path.to_string_lossy().into_owned(),
        DbKey::from_encryption_key(PROBE_DB_KEY),
    );
    if ephemeral {
        config.set_identity_mode(logos_chat::IdentityMode::Ephemeral);
    }
    let mut p2p = P2pConfig::default();
    p2p.preset = preset;
    p2p.log_level = std::env::var("PROBE_LOG_LEVEL").unwrap_or_else(|_| "ERROR".into());
    config.set_p2p_config(p2p);

    let (mut client, events) = match open(config) {
        Ok(pair) => pair,
        Err(error) => {
            emit(json!({ "type": "error", "error": format!("{error}") }));
            std::process::exit(1);
        }
    };

    emit(json!({
        "type": "ready",
        "address": client.addr(),
        "installation": client.installation_name(),
        "dir": dir.to_string_lossy(),
    }));

    let (commands_tx, commands_rx) = crossbeam_channel::unbounded::<String>();
    thread::spawn(move || {
        let stdin = std::io::stdin();
        for line in stdin.lock().lines() {
            match line {
                Ok(line) => {
                    if commands_tx.send(line).is_err() {
                        break;
                    }
                }
                Err(_) => break,
            }
        }
        // EOF: tell the main loop to quit.
        let _ = commands_tx.send(String::from("quit"));
    });

    loop {
        crossbeam_channel::select! {
            recv(commands_rx) -> command => {
                let Ok(command) = command else { break };
                if !handle_command(&mut client, command.trim()) {
                    break;
                }
            }
            recv(events) -> event => {
                match event {
                    Ok(event) => emit_event(&event),
                    Err(_) => {
                        emit(json!({ "type": "event", "event": "closed" }));
                    }
                }
            }
            default(Duration::from_millis(200)) => {}
        }
    }
}

fn emit(value: Value) {
    let mut stdout = std::io::stdout().lock();
    let _ = writeln!(stdout, "{value}");
    let _ = stdout.flush();
}

fn emit_event(event: &Event) {
    let value = match event {
        Event::ConversationStarted { convo_id, class } => json!({
            "type": "event",
            "event": "conversation_started",
            "convo_id": convo_id.as_ref(),
            "class": format!("{class:?}"),
        }),
        Event::MessageReceived {
            convo_id,
            content,
            sender,
            message_id,
            ..
        } => json!({
            "type": "event",
            "event": "message_received",
            "convo_id": convo_id.as_ref(),
            "sender": sender.account().to_string(),
            "signer": sender.signer().to_string(),
            "message_id": message_id,
            "content": String::from_utf8_lossy(content),
        }),
        Event::MessageAcked {
            convo_id,
            message_id,
            acked_by,
        } => json!({
            "type": "event",
            "event": "message_acked",
            "convo_id": convo_id.as_ref(),
            "message_id": message_id,
            "acked_by": acked_by.to_string(),
        }),
        Event::MessageDelivered {
            convo_id,
            message_id,
        } => json!({
            "type": "event",
            "event": "message_delivered",
            "convo_id": convo_id.as_ref(),
            "message_id": message_id,
        }),
        Event::ConversationMembersChanged { convo_id } => json!({
            "type": "event",
            "event": "members_changed",
            "convo_id": convo_id.as_ref(),
        }),
        Event::GroupSyncChanged { convo_id, state } => json!({
            "type": "event",
            "event": "group_sync",
            "convo_id": convo_id.as_ref(),
            "state": format!("{state:?}"),
        }),
        Event::ConversationRejoined { convo_id } => json!({
            "type": "event",
            "event": "rejoined",
            "convo_id": convo_id.as_ref(),
        }),
        Event::MessageMissing {
            convo_id,
            message_id,
            ..
        } => json!({
            "type": "event",
            "event": "message_missing",
            "convo_id": convo_id.as_ref(),
            "message_id": message_id,
        }),
        Event::InboundError { message } => json!({
            "type": "event",
            "event": "inbound_error",
            "message": message,
        }),
        other => json!({
            "type": "event",
            "event": "other",
            "debug": format!("{other:?}"),
        }),
    };
    emit(value);
}

/// Runs one command. Returns `false` when the probe should exit.
fn handle_command(client: &mut logos_chat::LogosChatClient, line: &str) -> bool {
    if line.is_empty() {
        return true;
    }
    let mut parts = line.splitn(3, ' ');
    let command = parts.next().unwrap_or("");
    let first = parts.next();
    let rest = parts.next();

    let result: Result<Value, String> = match command {
        "quit" | "exit" => return false,
        "addr" => Ok(json!({ "address": client.addr() })),
        "direct" => match first {
            Some(peer) => client
                .create_direct_conversation(peer)
                .map(|id| json!({ "convo_id": id }))
                .map_err(|e| e.to_string()),
            None => Err(std::string::String::from("usage: direct ADDR")),
        },
        "group" => match (first, rest) {
            (Some(name), desc) => client
                .create_group_conversation(&[], GroupMetadata::new(name, desc.unwrap_or("")))
                .map(|id| json!({ "convo_id": id }))
                .map_err(|e| e.to_string()),
            _ => Err(std::string::String::from("usage: group NAME [DESC]")),
        },
        "add" => match (first, rest) {
            (Some(convo), Some(peer)) => client
                .add_group_participants(convo, &[peer])
                .map(|()| json!({ "ok": true }))
                .map_err(|e| e.to_string()),
            _ => Err(std::string::String::from("usage: add CONVO ADDR")),
        },
        "send" => match (first, rest) {
            (Some(convo), Some(text)) => client
                .send_message(convo, text.as_bytes())
                .map(|id| json!({ "message_id": id }))
                .map_err(|e| e.to_string()),
            _ => Err(std::string::String::from("usage: send CONVO TEXT")),
        },
        "list" => client
            .list_all_conversations()
            .map(|ids| {
                let rows: Vec<Value> = ids
                    .into_iter()
                    .map(|id| {
                        json!({
                            "convo_id": id,
                            "can_send": client.can_send(&id),
                            "can_receive": client.can_receive(&id),
                            "type": client.convo_type(&id).unwrap_or("?"),
                        })
                    })
                    .collect();
                json!({ "conversations": rows })
            })
            .map_err(|e| e.to_string()),
        "members" => match first {
            Some(convo) => client
                .participants(convo)
                .map(|set| {
                    let mut list: Vec<String> = set.into_iter().map(|a| a.to_string()).collect();
                    list.sort();
                    json!({ "members": list })
                })
                .map_err(|e| e.to_string()),
            None => Err(std::string::String::from("usage: members CONVO")),
        },
        "meta" => match first {
            Some(convo) => client
                .group_metadata(convo)
                .map(|meta| json!({ "meta": format!("{meta:?}") }))
                .map_err(|e| e.to_string()),
            None => Err(std::string::String::from("usage: meta CONVO")),
        },
        "type" => match first {
            Some(convo) => client
                .convo_type(convo)
                .map(|kind| json!({ "kind": kind }))
                .map_err(|e| e.to_string()),
            None => Err(std::string::String::from("usage: type CONVO")),
        },
        "sync" => match first {
            Some(convo) => client
                .group_sync_state(convo)
                .map(|state| json!({ "state": format!("{state:?}") }))
                .map_err(|e| e.to_string()),
            None => Err(std::string::String::from("usage: sync CONVO")),
        },
        "can_send" => match first {
            Some(convo) => Ok(json!({ "can_send": client.can_send(convo) })),
            None => Err(std::string::String::from("usage: can_send CONVO")),
        },
        other => Err(format!("unknown command: {other}")),
    };

    match result {
        Ok(value) => emit(json!({ "type": "result", "command": command, "ok": true, "data": value })),
        Err(error) => emit(json!({ "type": "result", "command": command, "ok": false, "error": error })),
    }
    true
}
