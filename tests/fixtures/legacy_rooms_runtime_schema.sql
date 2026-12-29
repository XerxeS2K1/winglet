-- Schema (no rows) of a real pre-Hermes-1.1 rooms-runtime.sqlite written by Winglet on Hermes 1.0.x.
CREATE TABLE hosted_room_driver_leases (
            room_id TEXT PRIMARY KEY, gateway_id TEXT NOT NULL,
            authority_epoch INTEGER NOT NULL CHECK (authority_epoch >= 1), process_generation TEXT NOT NULL,
            lease_generation INTEGER NOT NULL CHECK (lease_generation >= 1),
            expires_at REAL NOT NULL, acquired_at REAL NOT NULL, updated_at REAL NOT NULL, released_at REAL,
            FOREIGN KEY (room_id) REFERENCES hosted_rooms(room_id));
CREATE TABLE hosted_room_driver_tasks (
            room_id TEXT NOT NULL, task_id TEXT NOT NULL, thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
            source_event_seq INTEGER NOT NULL CHECK (source_event_seq >= 1),
            payload_json TEXT NOT NULL, payload_digest TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'queued', 'running', 'settled', 'failed', 'cancelled', 'indeterminate', 'deferred', 'stopping')),
            execution_generation INTEGER NOT NULL DEFAULT 0 CHECK (execution_generation >= 0),
            cancel_generation INTEGER NOT NULL DEFAULT 0 CHECK (cancel_generation >= 0),
            run_gateway_id TEXT, run_process_generation TEXT, run_lease_generation INTEGER, cancel_id TEXT,
            settlement_id TEXT, settlement_status TEXT, result_json TEXT, created_at REAL NOT NULL,
            updated_at REAL NOT NULL, started_at REAL, terminal_at REAL, indeterminate_at REAL,
            PRIMARY KEY (room_id, task_id), UNIQUE (room_id, thread_id, turn_id),
            FOREIGN KEY (room_id) REFERENCES hosted_rooms(room_id));
CREATE TABLE hosted_room_events (
            room_id TEXT NOT NULL,
            seq INTEGER NOT NULL CHECK (seq >= 1),
            event_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            actor_json TEXT NOT NULL,
            authority_epoch INTEGER CHECK (authority_epoch IS NULL OR authority_epoch >= 1),
            payload_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (room_id, seq),
            UNIQUE (room_id, event_id),
            FOREIGN KEY (room_id) REFERENCES hosted_rooms(room_id)
        );
CREATE TABLE hosted_room_links (
            room_id TEXT NOT NULL,
            member_id TEXT NOT NULL,
            target_url TEXT NOT NULL,
            target_profile TEXT NOT NULL,
            grant TEXT NOT NULL,
            catalog_json TEXT NOT NULL,
            cancellation_scope_id TEXT NOT NULL,
            trace_id TEXT NOT NULL,
            transport_security TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ready',
            updated_at REAL NOT NULL,
            PRIMARY KEY (room_id, member_id)
        );
CREATE TABLE hosted_room_owed_revokes (
            room_id TEXT NOT NULL,
            member_id TEXT NOT NULL,
            grant_digest TEXT NOT NULL,
            target_url TEXT NOT NULL,
            grant TEXT NOT NULL,
            expires_at REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at REAL NOT NULL,
            created_at REAL NOT NULL,
            held INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (room_id, member_id, grant_digest)
        );
CREATE TABLE hosted_room_peer_reservations (
            room_id TEXT NOT NULL,
            member_id TEXT NOT NULL,
            target_profile TEXT NOT NULL,
            authority_gateway_id TEXT NOT NULL,
            authority_epoch INTEGER NOT NULL CHECK (authority_epoch >= 1),
            expires_at REAL NOT NULL,
            revoked_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (room_id, member_id, target_profile)
        );
CREATE TABLE hosted_room_policy_capacity (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), max_active_events INTEGER NOT NULL);
CREATE TABLE hosted_room_policy_cursors (
        room_id TEXT PRIMARY KEY, through_seq INTEGER NOT NULL DEFAULT 0,
        stopped_through_seq INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0);
CREATE TABLE hosted_room_policy_events (
        room_id TEXT NOT NULL, thread_id TEXT NOT NULL, discussion_event_id TEXT NOT NULL,
        seq INTEGER NOT NULL, event_json TEXT NOT NULL, PRIMARY KEY(room_id, seq));
CREATE TABLE hosted_room_policy_publications (
        room_id TEXT NOT NULL, task_id TEXT NOT NULL, kind TEXT NOT NULL,
        execution_generation INTEGER NOT NULL DEFAULT 0, seq INTEGER NOT NULL,
        PRIMARY KEY(room_id, task_id, kind, execution_generation));
CREATE TABLE hosted_room_policy_threads (
        room_id TEXT NOT NULL, thread_id TEXT NOT NULL, discussion_event_id TEXT NOT NULL,
        latest_user_seq INTEGER NOT NULL, completed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(room_id, thread_id));
CREATE TABLE hosted_room_policy_transcript (
        room_id TEXT NOT NULL, thread_id TEXT NOT NULL, seq INTEGER NOT NULL,
        kind TEXT NOT NULL, settled_seq INTEGER, PRIMARY KEY(room_id, thread_id, seq));
CREATE TABLE hosted_room_policy_transcript_state (
        room_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL);
CREATE TABLE hosted_room_policy_watermarks (
        room_id TEXT NOT NULL, thread_id TEXT NOT NULL, member_id TEXT NOT NULL,
        seen_through_seq INTEGER NOT NULL, PRIMARY KEY(room_id, thread_id, member_id));
CREATE TABLE hosted_room_remote_runs (
            room_id TEXT NOT NULL,
            home_install_id TEXT NOT NULL,
            authority_gateway_id TEXT NOT NULL,
            authority_epoch INTEGER NOT NULL CHECK (authority_epoch >= 1),
            member_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            execution_generation INTEGER NOT NULL CHECK (execution_generation >= 1),
            target_install_id TEXT NOT NULL,
            target_profile TEXT NOT NULL,
            run_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (
                room_id, home_install_id, authority_gateway_id, authority_epoch,
                member_id, target_install_id, target_profile, task_id,
                execution_generation
            )
        );
CREATE TABLE hosted_room_retired_ids (
            room_id TEXT PRIMARY KEY,
            retired_at REAL NOT NULL
        );
CREATE TABLE hosted_room_revoked_grants (
            scope_key TEXT PRIMARY KEY,
            expires_at REAL NOT NULL,
            revoked_before REAL NOT NULL
        );
CREATE TABLE hosted_room_work_records_invalid (
        evidence_id INTEGER PRIMARY KEY, source_table TEXT NOT NULL,
        room_id TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL, record_json TEXT NOT NULL,
        target_install_id TEXT, route_generation TEXT, status TEXT,
        disposition TEXT NOT NULL CHECK(disposition='invalid'));
CREATE TABLE hosted_room_work_records_pending (
            room_id TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL, record_json TEXT NOT NULL,
            producer_gateway_id TEXT NOT NULL, producer_epoch INTEGER NOT NULL,
            disposition TEXT NOT NULL CHECK(disposition IN ('current','superseded_authority','historical','invalid')),
            target_install_id TEXT NOT NULL, route_generation TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY(room_id,producer_gateway_id,producer_epoch,target_install_id),
            FOREIGN KEY(room_id) REFERENCES hosted_rooms(room_id) ON DELETE CASCADE);
CREATE TABLE hosted_room_work_records_source (
            room_id TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL, record_json TEXT NOT NULL,
            producer_gateway_id TEXT NOT NULL, producer_epoch INTEGER NOT NULL,
            disposition TEXT NOT NULL CHECK(disposition IN ('current','superseded_authority','historical','invalid')),
             PRIMARY KEY(room_id,producer_gateway_id,producer_epoch),
            FOREIGN KEY(room_id) REFERENCES hosted_rooms(room_id) ON DELETE CASCADE);
CREATE TABLE hosted_rooms (
            room_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            members_json TEXT NOT NULL,
            authority_gateway_id TEXT NOT NULL,
            authority_epoch INTEGER NOT NULL DEFAULT 1 CHECK (authority_epoch >= 1),
            next_seq INTEGER NOT NULL DEFAULT 1 CHECK (next_seq >= 1),
            event_bytes INTEGER NOT NULL DEFAULT 0 CHECK (event_bytes >= 0),
            revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            disbanded_at REAL
        );
CREATE INDEX idx_hosted_room_driver_tasks_status
           ON hosted_room_driver_tasks(room_id, status, source_event_seq, created_at, task_id);
CREATE INDEX idx_hosted_room_events_cursor ON hosted_room_events(room_id, seq);
CREATE INDEX idx_hosted_room_events_kind ON hosted_room_events(room_id, kind, seq);
CREATE INDEX idx_hosted_room_policy_events_active
        ON hosted_room_policy_events(room_id, discussion_event_id, seq);
CREATE INDEX idx_hosted_room_policy_pending
        ON hosted_room_policy_threads(room_id, completed, latest_user_seq, thread_id);
CREATE INDEX idx_hosted_room_user_thread
       ON hosted_room_events(room_id, json_extract(payload_json, '$.thread_id'), seq)
       WHERE kind='message.user';
CREATE TRIGGER trg_hosted_room_work_records_pending_budget_v4_insert
                BEFORE INSERT ON hosted_room_work_records_pending WHEN (
                    ((20+COALESCE(length(CAST(NEW.room_id AS BLOB)),0)+COALESCE(length(CAST(NEW.revision AS BLOB)),0)+COALESCE(length(CAST(NEW.digest AS BLOB)),0)+COALESCE(length(CAST(NEW.record_json AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_epoch AS BLOB)),0)+COALESCE(length(CAST(NEW.target_install_id AS BLOB)),0)+COALESCE(length(CAST(NEW.route_generation AS BLOB)),0)+COALESCE(length(CAST(NEW.status AS BLOB)),0))>(COALESCE((SELECT 20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0) FROM hosted_room_work_records_pending WHERE room_id=NEW.room_id AND producer_gateway_id=NEW.producer_gateway_id AND producer_epoch=NEW.producer_epoch AND target_install_id=NEW.target_install_id),0)) AND ((SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)),0) FROM hosted_room_work_records_source) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_pending) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(source_table AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_invalid))-(COALESCE((SELECT 20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0) FROM hosted_room_work_records_pending WHERE room_id=NEW.room_id AND producer_gateway_id=NEW.producer_gateway_id AND producer_epoch=NEW.producer_epoch AND target_install_id=NEW.target_install_id),0))+(20+COALESCE(length(CAST(NEW.room_id AS BLOB)),0)+COALESCE(length(CAST(NEW.revision AS BLOB)),0)+COALESCE(length(CAST(NEW.digest AS BLOB)),0)+COALESCE(length(CAST(NEW.record_json AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_epoch AS BLOB)),0)+COALESCE(length(CAST(NEW.target_install_id AS BLOB)),0)+COALESCE(length(CAST(NEW.route_generation AS BLOB)),0)+COALESCE(length(CAST(NEW.status AS BLOB)),0))>4194304)
                    OR ((SELECT COUNT(*) FROM hosted_room_work_records_pending WHERE room_id=NEW.room_id AND producer_gateway_id=NEW.producer_gateway_id AND producer_epoch=NEW.producer_epoch AND target_install_id=NEW.target_install_id)=0 AND ((SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)),0) FROM hosted_room_work_records_source) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_pending) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(source_table AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_invalid)>4194304 OR (SELECT COUNT(*) FROM hosted_room_work_records_source) + (SELECT COUNT(*) FROM hosted_room_work_records_pending) + (SELECT COUNT(*) FROM hosted_room_work_records_invalid)+1>512)))
                BEGIN SELECT RAISE(ABORT, 'work record storage is full'); END;
CREATE TRIGGER trg_hosted_room_work_records_pending_budget_v4_update
                BEFORE UPDATE ON hosted_room_work_records_pending WHEN (
                    ((20+COALESCE(length(CAST(NEW.room_id AS BLOB)),0)+COALESCE(length(CAST(NEW.revision AS BLOB)),0)+COALESCE(length(CAST(NEW.digest AS BLOB)),0)+COALESCE(length(CAST(NEW.record_json AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_epoch AS BLOB)),0)+COALESCE(length(CAST(NEW.target_install_id AS BLOB)),0)+COALESCE(length(CAST(NEW.route_generation AS BLOB)),0)+COALESCE(length(CAST(NEW.status AS BLOB)),0))>(20+COALESCE(length(CAST(OLD.room_id AS BLOB)),0)+COALESCE(length(CAST(OLD.revision AS BLOB)),0)+COALESCE(length(CAST(OLD.digest AS BLOB)),0)+COALESCE(length(CAST(OLD.record_json AS BLOB)),0)+COALESCE(length(CAST(OLD.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(OLD.producer_epoch AS BLOB)),0)+COALESCE(length(CAST(OLD.target_install_id AS BLOB)),0)+COALESCE(length(CAST(OLD.route_generation AS BLOB)),0)+COALESCE(length(CAST(OLD.status AS BLOB)),0)) AND ((SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)),0) FROM hosted_room_work_records_source) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_pending) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(source_table AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_invalid))-(20+COALESCE(length(CAST(OLD.room_id AS BLOB)),0)+COALESCE(length(CAST(OLD.revision AS BLOB)),0)+COALESCE(length(CAST(OLD.digest AS BLOB)),0)+COALESCE(length(CAST(OLD.record_json AS BLOB)),0)+COALESCE(length(CAST(OLD.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(OLD.producer_epoch AS BLOB)),0)+COALESCE(length(CAST(OLD.target_install_id AS BLOB)),0)+COALESCE(length(CAST(OLD.route_generation AS BLOB)),0)+COALESCE(length(CAST(OLD.status AS BLOB)),0))+(20+COALESCE(length(CAST(NEW.room_id AS BLOB)),0)+COALESCE(length(CAST(NEW.revision AS BLOB)),0)+COALESCE(length(CAST(NEW.digest AS BLOB)),0)+COALESCE(length(CAST(NEW.record_json AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_epoch AS BLOB)),0)+COALESCE(length(CAST(NEW.target_install_id AS BLOB)),0)+COALESCE(length(CAST(NEW.route_generation AS BLOB)),0)+COALESCE(length(CAST(NEW.status AS BLOB)),0))>4194304)
                    OR (1=0 AND ((SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)),0) FROM hosted_room_work_records_source) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_pending) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(source_table AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_invalid)>4194304 OR (SELECT COUNT(*) FROM hosted_room_work_records_source) + (SELECT COUNT(*) FROM hosted_room_work_records_pending) + (SELECT COUNT(*) FROM hosted_room_work_records_invalid)+1>512)))
                BEGIN SELECT RAISE(ABORT, 'work record storage is full'); END;
CREATE TRIGGER trg_hosted_room_work_records_pending_delete_v2 BEFORE DELETE ON hosted_room_work_records_pending
            WHEN OLD.disposition!='current' AND EXISTS (SELECT 1 FROM hosted_rooms
                WHERE room_id=OLD.room_id AND disbanded_at IS NULL)
            BEGIN SELECT RAISE(ABORT, 'historical work record is immutable'); END;
CREATE TRIGGER trg_hosted_room_work_records_pending_immutable_v2
            BEFORE UPDATE ON hosted_room_work_records_pending WHEN
                NEW.room_id!=OLD.room_id OR NEW.producer_gateway_id!=OLD.producer_gateway_id
                OR NEW.producer_epoch!=OLD.producer_epoch
                OR (OLD.disposition!='current' AND (NEW.record_json!=OLD.record_json OR NEW.revision!=OLD.revision
                    OR NEW.digest!=OLD.digest OR NEW.disposition!=OLD.disposition))
            BEGIN SELECT RAISE(ABORT, 'historical work record is immutable'); END;
CREATE TRIGGER trg_hosted_room_work_records_pending_replace_v2
            BEFORE INSERT ON hosted_room_work_records_pending WHEN EXISTS (SELECT 1 FROM hosted_room_work_records_pending p WHERE p.room_id=NEW.room_id
                AND p.producer_gateway_id=NEW.producer_gateway_id AND p.producer_epoch=NEW.producer_epoch
                 AND p.target_install_id=NEW.target_install_id AND p.disposition!='current')
            BEGIN SELECT RAISE(ABORT, 'historical work record is immutable'); END;
CREATE TRIGGER trg_hosted_room_work_records_source_budget_v4_insert
                BEFORE INSERT ON hosted_room_work_records_source WHEN (
                    ((20+COALESCE(length(CAST(NEW.room_id AS BLOB)),0)+COALESCE(length(CAST(NEW.revision AS BLOB)),0)+COALESCE(length(CAST(NEW.digest AS BLOB)),0)+COALESCE(length(CAST(NEW.record_json AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_epoch AS BLOB)),0))>(COALESCE((SELECT 20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0) FROM hosted_room_work_records_source WHERE room_id=NEW.room_id AND producer_gateway_id=NEW.producer_gateway_id AND producer_epoch=NEW.producer_epoch),0)) AND ((SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)),0) FROM hosted_room_work_records_source) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_pending) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(source_table AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_invalid))-(COALESCE((SELECT 20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0) FROM hosted_room_work_records_source WHERE room_id=NEW.room_id AND producer_gateway_id=NEW.producer_gateway_id AND producer_epoch=NEW.producer_epoch),0))+(20+COALESCE(length(CAST(NEW.room_id AS BLOB)),0)+COALESCE(length(CAST(NEW.revision AS BLOB)),0)+COALESCE(length(CAST(NEW.digest AS BLOB)),0)+COALESCE(length(CAST(NEW.record_json AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_epoch AS BLOB)),0))>4194304)
                    OR ((SELECT COUNT(*) FROM hosted_room_work_records_source WHERE room_id=NEW.room_id AND producer_gateway_id=NEW.producer_gateway_id AND producer_epoch=NEW.producer_epoch)=0 AND ((SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)),0) FROM hosted_room_work_records_source) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_pending) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(source_table AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_invalid)>4194304 OR (SELECT COUNT(*) FROM hosted_room_work_records_source) + (SELECT COUNT(*) FROM hosted_room_work_records_pending) + (SELECT COUNT(*) FROM hosted_room_work_records_invalid)+1>512)))
                BEGIN SELECT RAISE(ABORT, 'work record storage is full'); END;
CREATE TRIGGER trg_hosted_room_work_records_source_budget_v4_update
                BEFORE UPDATE ON hosted_room_work_records_source WHEN (
                    ((20+COALESCE(length(CAST(NEW.room_id AS BLOB)),0)+COALESCE(length(CAST(NEW.revision AS BLOB)),0)+COALESCE(length(CAST(NEW.digest AS BLOB)),0)+COALESCE(length(CAST(NEW.record_json AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_epoch AS BLOB)),0))>(20+COALESCE(length(CAST(OLD.room_id AS BLOB)),0)+COALESCE(length(CAST(OLD.revision AS BLOB)),0)+COALESCE(length(CAST(OLD.digest AS BLOB)),0)+COALESCE(length(CAST(OLD.record_json AS BLOB)),0)+COALESCE(length(CAST(OLD.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(OLD.producer_epoch AS BLOB)),0)) AND ((SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)),0) FROM hosted_room_work_records_source) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_pending) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(source_table AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_invalid))-(20+COALESCE(length(CAST(OLD.room_id AS BLOB)),0)+COALESCE(length(CAST(OLD.revision AS BLOB)),0)+COALESCE(length(CAST(OLD.digest AS BLOB)),0)+COALESCE(length(CAST(OLD.record_json AS BLOB)),0)+COALESCE(length(CAST(OLD.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(OLD.producer_epoch AS BLOB)),0))+(20+COALESCE(length(CAST(NEW.room_id AS BLOB)),0)+COALESCE(length(CAST(NEW.revision AS BLOB)),0)+COALESCE(length(CAST(NEW.digest AS BLOB)),0)+COALESCE(length(CAST(NEW.record_json AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(NEW.producer_epoch AS BLOB)),0))>4194304)
                    OR (1=0 AND ((SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)),0) FROM hosted_room_work_records_source) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(producer_gateway_id AS BLOB)),0)+COALESCE(length(CAST(producer_epoch AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_pending) + (SELECT COALESCE(SUM(20+COALESCE(length(CAST(room_id AS BLOB)),0)+COALESCE(length(CAST(revision AS BLOB)),0)+COALESCE(length(CAST(digest AS BLOB)),0)+COALESCE(length(CAST(record_json AS BLOB)),0)+COALESCE(length(CAST(source_table AS BLOB)),0)+COALESCE(length(CAST(target_install_id AS BLOB)),0)+COALESCE(length(CAST(route_generation AS BLOB)),0)+COALESCE(length(CAST(status AS BLOB)),0)),0) FROM hosted_room_work_records_invalid)>4194304 OR (SELECT COUNT(*) FROM hosted_room_work_records_source) + (SELECT COUNT(*) FROM hosted_room_work_records_pending) + (SELECT COUNT(*) FROM hosted_room_work_records_invalid)+1>512)))
                BEGIN SELECT RAISE(ABORT, 'work record storage is full'); END;
CREATE TRIGGER trg_hosted_room_work_records_source_delete_v2 BEFORE DELETE ON hosted_room_work_records_source
            WHEN OLD.disposition!='current' AND EXISTS (SELECT 1 FROM hosted_rooms
                WHERE room_id=OLD.room_id AND disbanded_at IS NULL)
            BEGIN SELECT RAISE(ABORT, 'historical work record is immutable'); END;
CREATE TRIGGER trg_hosted_room_work_records_source_immutable_v2
            BEFORE UPDATE ON hosted_room_work_records_source WHEN
                NEW.room_id!=OLD.room_id OR NEW.producer_gateway_id!=OLD.producer_gateway_id
                OR NEW.producer_epoch!=OLD.producer_epoch
                OR (OLD.disposition!='current' AND (NEW.record_json!=OLD.record_json OR NEW.revision!=OLD.revision
                    OR NEW.digest!=OLD.digest OR NEW.disposition!=OLD.disposition))
            BEGIN SELECT RAISE(ABORT, 'historical work record is immutable'); END;
CREATE TRIGGER trg_hosted_room_work_records_source_replace_v2
            BEFORE INSERT ON hosted_room_work_records_source WHEN EXISTS (SELECT 1 FROM hosted_room_work_records_source p WHERE p.room_id=NEW.room_id
                AND p.producer_gateway_id=NEW.producer_gateway_id AND p.producer_epoch=NEW.producer_epoch
                 AND p.disposition!='current')
            BEGIN SELECT RAISE(ABORT, 'historical work record is immutable'); END;
CREATE TRIGGER trg_work_authority_transition_v2
        AFTER UPDATE OF authority_gateway_id,authority_epoch ON hosted_rooms BEGIN
        UPDATE hosted_room_work_records_source SET disposition='historical' WHERE room_id=NEW.room_id AND disposition='current'
            AND (producer_gateway_id!=NEW.authority_gateway_id OR producer_epoch!=NEW.authority_epoch);
        UPDATE hosted_room_work_records_pending SET disposition=CASE WHEN status='acked' THEN 'historical' ELSE 'superseded_authority' END
            WHERE room_id=NEW.room_id AND disposition='current'
            AND (producer_gateway_id!=NEW.authority_gateway_id OR producer_epoch!=NEW.authority_epoch);
        END;
CREATE TRIGGER trg_work_invalid_delete
            BEFORE DELETE ON hosted_room_work_records_invalid
            BEGIN SELECT RAISE(ABORT, 'invalid work evidence is immutable'); END;
CREATE TRIGGER trg_work_invalid_insert
            BEFORE INSERT ON hosted_room_work_records_invalid
            BEGIN SELECT RAISE(ABORT, 'invalid work evidence is immutable'); END;
CREATE TRIGGER trg_work_invalid_update
            BEFORE UPDATE ON hosted_room_work_records_invalid
            BEGIN SELECT RAISE(ABORT, 'invalid work evidence is immutable'); END;
CREATE TRIGGER trg_work_pending_outcome_v2 BEFORE UPDATE ON hosted_room_work_records_pending
        WHEN OLD.disposition!='current' AND (NEW.status!=OLD.status OR NEW.route_generation!=OLD.route_generation
            OR NEW.target_install_id!=OLD.target_install_id)
        BEGIN SELECT RAISE(ABORT, 'historical delivery outcome is immutable'); END;
