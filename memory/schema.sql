-- heart-core memory schema (generated from production 2026-12-29)

CREATE TABLE memories (
                      id TEXT PRIMARY KEY,
                      user_qq TEXT,
                      scope TEXT DEFAULT 'public',
                      type TEXT,
                      judgment TEXT NOT NULL,
                      reasoning TEXT,
                      tags TEXT,
                      strength REAL DEFAULT 1.0,
                      created_at INTEGER,
                      last_recalled INTEGER DEFAULT 0,
                      useful_count INTEGER DEFAULT 0,
                      active INTEGER DEFAULT 1
                    , embedding TEXT, retired_at INTEGER DEFAULT 0, episode_id TEXT DEFAULT '', S REAL DEFAULT 0, S_at INTEGER DEFAULT 0, stage INTEGER DEFAULT 0, predict TEXT DEFAULT '', awaiting INTEGER DEFAULT 0, expect_at INTEGER DEFAULT 0, impact INTEGER DEFAULT 0);

CREATE VIRTUAL TABLE memories_fts
                      USING fts5(bigrams, tokenize='unicode61');

CREATE TABLE entities (
          id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
          summary TEXT DEFAULT '', summary_at INTEGER DEFAULT 0,
          weight REAL DEFAULT 1.0, embedding TEXT, pending_merge TEXT DEFAULT '',
          created_at INTEGER, updated_at INTEGER
        , S REAL DEFAULT 0, S_at INTEGER DEFAULT 0, mirror REAL DEFAULT 0.5, mirror_text TEXT DEFAULT '', mirror_at INTEGER DEFAULT 0);

CREATE TABLE episodes (
                      id TEXT PRIMARY KEY,
                      cid TEXT, qq TEXT, scope TEXT,
                      start_at INTEGER, end_at INTEGER, turns INTEGER DEFAULT 0,
                      summary TEXT, feeling TEXT, mood TEXT, mood_tag TEXT,
                      open_loop TEXT, status TEXT DEFAULT 'open',
                      merged_into TEXT DEFAULT '', embedding TEXT,
                      created_at INTEGER
                    , loop_tension REAL DEFAULT 0, nudged_at INTEGER DEFAULT 0, source TEXT DEFAULT '对话', impact INTEGER DEFAULT 0, S REAL DEFAULT 0, S_at INTEGER DEFAULT 0, stage INTEGER DEFAULT 0, tags TEXT DEFAULT '', answered TEXT DEFAULT '', waited_min INTEGER DEFAULT 0);

CREATE TABLE raw_msgs (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      cid TEXT, qq TEXT, role TEXT,
                      text TEXT, at INTEGER
                    , name TEXT DEFAULT '');

CREATE TABLE gate_state(key TEXT PRIMARY KEY, val TEXT NOT NULL, at INTEGER NOT NULL);

CREATE TABLE history(cid TEXT PRIMARY KEY, entries TEXT NOT NULL, last_at INTEGER NOT NULL, since INTEGER NOT NULL);

CREATE TABLE recall_log(kind TEXT NOT NULL, item_id TEXT NOT NULL, at INTEGER NOT NULL);

CREATE TABLE links( src_kind TEXT NOT NULL, src_id TEXT NOT NULL, dst_kind TEXT NOT NULL, dst_id TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY(src_kind, src_id, dst_kind, dst_id));

CREATE INDEX idx_mem_user ON memories(user_qq);

CREATE INDEX idx_mem_active ON memories(active, strength);

CREATE INDEX idx_ent_kind ON entities(kind, weight);

CREATE INDEX idx_ep_cid ON episodes(cid, end_at);

CREATE INDEX idx_ep_status ON episodes(status);

CREATE INDEX idx_raw_cid ON raw_msgs(cid, at);

CREATE INDEX idx_recall_item ON recall_log(item_id, at);

CREATE INDEX idx_links_src ON links(src_kind, src_id);
