//! Application-side persistence for the probe.
//!
//! `libchat` does not store message bodies, and in this revision it restores
//! only some `GroupV1` conversations. Everything a chat UI needs to show after
//! a restart therefore lives in the probe's own SQLite file (`app.db`, next to
//! libchat's `chat.db`):
//!
//! - messages go through `message-store` (`message_store_*` tables), with the
//!   conversation id as the chat id for now;
//! - conversations get the probe's own `app_conversations` table: class,
//!   protocol, group title and description, members and activity timestamps.
//!
//! The probe writes to `app.db` without a key; a real client would use
//! SQLCipher on the same connection, as `message-store` expects.

use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use message_store::rusqlite::{self, Connection, params};
use message_store::{Direction, Message, MessageStore, StoredMessage};
use serde_json::{Value, json};

/// One row of the probe's conversation table.
pub struct Conversation {
    pub convo_id: String,
    /// `direct` or `group`.
    pub class: String,
    /// Protocol name reported by libchat (`DirectV1`, `GroupV1`, `GroupV3`),
    /// when the library still knows the conversation.
    pub protocol: Option<String>,
    pub title: String,
    pub description: String,
    pub members: Vec<String>,
}

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS app_conversations (
    convo_id TEXT PRIMARY KEY,
    class TEXT NOT NULL,
    protocol TEXT,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    members TEXT NOT NULL DEFAULT '[]',
    created_at_ms INTEGER NOT NULL,
    last_activity_ms INTEGER NOT NULL
);
";

/// Milliseconds since the Unix epoch.
pub fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

pub struct AppStore {
    conn: Connection,
}

impl AppStore {
    /// Opens `app.db`, creating the message-store tables and the probe's own
    /// conversation table when needed. Safe to call on every start.
    ///
    /// # Errors
    ///
    /// Returns the SQLite error when the file cannot be opened or migrated.
    pub fn open(path: &Path) -> rusqlite::Result<Self> {
        Self::from_conn(Connection::open(path)?)
    }

    fn from_conn(mut conn: Connection) -> rusqlite::Result<Self> {
        MessageStore::migrate(&mut conn)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self { conn })
    }

    /// Records a message body and bumps the conversation's activity time.
    ///
    /// # Errors
    ///
    /// Returns the SQLite error from `message-store`.
    pub fn record_message(&self, message: &Message) -> rusqlite::Result<i64> {
        let seq = MessageStore::new(&self.conn).record(message)?;
        self.conn.execute(
            "UPDATE app_conversations SET last_activity_ms = ?2 WHERE convo_id = ?1",
            params![message.convo_id, message.timestamp_ms],
        )?;
        Ok(seq)
    }

    /// Marks a sent message delivered by its conversation and message id.
    ///
    /// # Errors
    ///
    /// Returns the SQLite error from `message-store`.
    pub fn mark_delivered(&self, convo_id: &str, message_id: &str) -> rusqlite::Result<bool> {
        MessageStore::new(&self.conn).mark_delivered(convo_id, message_id)
    }

    /// The newest `limit` stored messages of a conversation, oldest first.
    ///
    /// # Errors
    ///
    /// Returns the SQLite error from `message-store`.
    pub fn messages(&self, convo_id: &str, limit: usize) -> rusqlite::Result<Vec<StoredMessage>> {
        MessageStore::new(&self.conn).messages(convo_id, None, limit)
    }

    /// The stored class (`direct`/`group`) of a conversation, if it is known.
    ///
    /// # Errors
    ///
    /// Returns the SQLite error when the query fails.
    pub fn class_of(&self, convo_id: &str) -> rusqlite::Result<Option<String>> {
        match self.conn.query_row(
            "SELECT class FROM app_conversations WHERE convo_id = ?1",
            [convo_id],
            |row| row.get(0),
        ) {
            Ok(class) => Ok(Some(class)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(error) => Err(error),
        }
    }

    /// Inserts or replaces a conversation row as a whole. `created_at_ms` is
    /// kept from the first save.
    ///
    /// # Errors
    ///
    /// Returns the SQLite error when the insert fails.
    pub fn save_conversation(&self, convo: &Conversation) -> rusqlite::Result<()> {
        let members = serde_json::to_string(&convo.members).unwrap_or_else(|_| "[]".into());
        let now = now_ms();
        self.conn.execute(
            "INSERT INTO app_conversations (
                convo_id, class, protocol, title, description, members,
                created_at_ms, last_activity_ms
            ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?7)
            ON CONFLICT(convo_id) DO UPDATE SET
                class = excluded.class,
                protocol = COALESCE(excluded.protocol, app_conversations.protocol),
                title = excluded.title,
                description = excluded.description,
                members = excluded.members,
                last_activity_ms = excluded.last_activity_ms",
            params![
                convo.convo_id,
                convo.class,
                convo.protocol,
                convo.title,
                convo.description,
                members,
                now,
            ],
        )?;
        Ok(())
    }

    /// All stored conversations, most recent activity first. `live` marks
    /// the ones libchat itself still knows in this process.
    ///
    /// # Errors
    ///
    /// Returns the SQLite error when the query fails.
    pub fn conversations(&self, live_ids: &[String]) -> rusqlite::Result<Vec<Value>> {
        let mut stmt = self.conn.prepare(
            "SELECT convo_id, class, protocol, title, description, members,
                    created_at_ms, last_activity_ms
             FROM app_conversations
             ORDER BY last_activity_ms DESC, convo_id",
        )?;
        let rows = stmt.query_map([], |row| {
            let members_json: String = row.get(5)?;
            let members: Vec<String> = serde_json::from_str(&members_json).unwrap_or_default();
            let convo_id: String = row.get(0)?;
            Ok(json!({
                "convo_id": convo_id,
                "class": row.get::<_, String>(1)?,
                "protocol": row.get::<_, Option<String>>(2)?,
                "title": row.get::<_, String>(3)?,
                "description": row.get::<_, String>(4)?,
                "members": members,
                "created_at_ms": row.get::<_, i64>(6)?,
                "last_activity_ms": row.get::<_, i64>(7)?,
                "live": live_ids.contains(&convo_id),
            }))
        })?;
        rows.collect()
    }
}

/// Whether a message was sent or received, as stored.
pub fn direction_str(direction: Direction) -> &'static str {
    match direction {
        Direction::Sent => "sent",
        Direction::Received => "received",
    }
}

/// Maps libchat's protocol name to the conversation class. For a direct
/// conversation the initiator reports `DirectV1` and the peer `GroupV1`.
pub fn class_from_protocol(protocol: Option<&str>) -> &'static str {
    match protocol {
        Some("DirectV1" | "GroupV1") => "direct",
        Some("GroupV3") => "group",
        _ => "unknown",
    }
}

/// JSON form of one stored message for the `history` command.
pub fn stored_message_json(stored: &StoredMessage) -> Value {
    let message = &stored.message;
    json!({
        "seq": stored.seq,
        "direction": direction_str(message.direction),
        "convo_id": message.convo_id,
        "sender": message.sender_account,
        "sender_installation": message.sender_installation,
        "message_id": message.message_id,
        "timestamp_ms": message.timestamp_ms,
        "delivered": stored.delivered,
        "content": String::from_utf8_lossy(&message.content),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store() -> AppStore {
        AppStore::from_conn(Connection::open_in_memory().unwrap()).unwrap()
    }

    fn convo(id: &str, class: &str) -> Conversation {
        Conversation {
            convo_id: id.into(),
            class: class.into(),
            protocol: Some("GroupV3".into()),
            title: "Team".into(),
            description: "desc".into(),
            members: vec!["alice".into(), "bob".into()],
        }
    }

    fn message(convo_id: &str, direction: Direction, content: &str) -> Message {
        Message {
            chat_id: convo_id.into(),
            convo_id: convo_id.into(),
            direction,
            sender_account: Some("alice".into()),
            sender_installation: Some("alice-inst".into()),
            message_id: Some(content.into()),
            timestamp_ms: 1_800_000_000_000,
            content: content.as_bytes().to_vec(),
        }
    }

    fn list_rows(store: &AppStore, live: &[String]) -> Vec<Value> {
        store.conversations(live).unwrap()
    }

    #[test]
    fn a_conversation_round_trips_with_its_members_and_class() {
        let store = store();
        store.save_conversation(&convo("c1", "group")).unwrap();

        assert_eq!(store.class_of("c1").unwrap().as_deref(), Some("group"));
        assert_eq!(store.class_of("other").unwrap(), None);
        let rows = list_rows(&store, &["c1".to_string()]);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["convo_id"], "c1");
        assert_eq!(rows[0]["protocol"], "GroupV3");
        assert_eq!(rows[0]["title"], "Team");
        assert_eq!(rows[0]["description"], "desc");
        assert_eq!(rows[0]["members"], json!(["alice", "bob"]));
        assert_eq!(rows[0]["live"], true);
        assert_eq!(list_rows(&store, &[])[0]["live"], false);
    }

    #[test]
    fn saving_again_updates_the_row_and_keeps_created_at() {
        let store = store();
        store.save_conversation(&convo("c1", "group")).unwrap();
        let created = list_rows(&store, &[])[0]["created_at_ms"].clone();
        std::thread::sleep(std::time::Duration::from_millis(5));

        let mut updated = convo("c1", "group");
        updated.title = "Renamed".into();
        updated.members = vec!["alice".into()];
        updated.protocol = None;
        store.save_conversation(&updated).unwrap();

        let rows = list_rows(&store, &[]);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["created_at_ms"], created);
        assert_eq!(rows[0]["title"], "Renamed");
        assert_eq!(rows[0]["members"], json!(["alice"]));
        // A missing protocol from a later refresh keeps the stored one.
        assert_eq!(rows[0]["protocol"], "GroupV3");
    }

    #[test]
    fn messages_keep_direction_sender_and_order() {
        let store = store();
        store.save_conversation(&convo("c1", "group")).unwrap();
        let sent = store
            .record_message(&message("c1", Direction::Sent, "first"))
            .unwrap();
        let received = store
            .record_message(&message("c1", Direction::Received, "second"))
            .unwrap();
        store
            .record_message(&message("c2", Direction::Received, "elsewhere"))
            .unwrap();

        assert!(received > sent);
        let page = store.messages("c1", 10).unwrap();
        assert_eq!(page.len(), 2);
        assert_eq!(page[0].message.content, b"first");
        assert_eq!(page[0].message.direction, Direction::Sent);
        assert_eq!(page[1].message.content, b"second");
        assert_eq!(page[1].message.direction, Direction::Received);
        assert_eq!(page[0].message.sender_account.as_deref(), Some("alice"));
        assert_eq!(
            page[0].message.sender_installation.as_deref(),
            Some("alice-inst")
        );
        // The newest limit messages come back oldest first.
        let newest = store.messages("c1", 1).unwrap();
        assert_eq!(newest.len(), 1);
        assert_eq!(newest[0].message.content, b"second");
    }

    #[test]
    fn marking_delivered_sets_the_flag_once() {
        let store = store();
        store.save_conversation(&convo("c1", "group")).unwrap();
        store
            .record_message(&message("c1", Direction::Sent, "m1"))
            .unwrap();
        store
            .record_message(&message("c1", Direction::Received, "m2"))
            .unwrap();

        assert!(store.mark_delivered("c1", "m1").unwrap());
        assert!(!store.mark_delivered("c1", "m1").unwrap());
        assert!(!store.mark_delivered("c1", "missing").unwrap());
        assert!(!store.mark_delivered("c2", "m1").unwrap());

        let page = store.messages("c1", 10).unwrap();
        let flags: Vec<bool> = page.iter().map(|m| m.delivered).collect();
        assert_eq!(flags, [true, false]);
        let json = stored_message_json(&page[0]);
        assert_eq!(json["direction"], "sent");
        assert_eq!(json["content"], "m1");
        assert_eq!(json["delivered"], true);
    }

    #[test]
    fn conversations_list_most_recent_activity_first() {
        let store = store();
        store.save_conversation(&convo("old", "group")).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(3));
        store.save_conversation(&convo("new", "direct")).unwrap();

        let rows = list_rows(&store, &[]);
        let ids: Vec<&str> = rows
            .iter()
            .map(|row| row["convo_id"].as_str().unwrap())
            .collect();
        assert_eq!(ids, ["new", "old"]);
    }
}
