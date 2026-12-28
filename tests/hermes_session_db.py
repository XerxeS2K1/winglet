"""One way for tests to put sessions and messages into a real Hermes session store.

Hermes v1.1 keeps them behind its storage interface (`SessionStore.persistence`); older Hermes keeps
them in `hermes_state.SessionDB`, pinned onto the store as `store._db`. Tests call the same four
methods either way. Imported only by tests that already skipped without Hermes.
"""


class StoreDb:
    def __init__(self, persistence):
        self.p = persistence

    def create_session(self, session_id, source, model=None, parent_session_id=None, **extra):
        from persistence.conversation.sessions import NewSession, SessionLineageKind
        kind = SessionLineageKind.NONE if parent_session_id is None else SessionLineageKind.BRANCH
        self.p.sessions.create(NewSession(session_id=session_id, source=source, model=model,
                                          parent_session_id=parent_session_id, lineage_kind=kind))

    def append_message(self, session_id, role, content, platform_message_id=None, **extra):
        from persistence.conversation.messages import NewMessage
        self.p.messages.append(session_id, NewMessage(role=role, content=content,
                                                      platform_message_id=platform_message_id))

    def get_messages(self, session_id):
        return list(self.p.messages.read_transcript(session_id))

    def close(self):
        pass  # the SessionStore owns the storage handle


def session_db(store, path):
    """A db-like object over `store`: its storage interface when it has one, else a pinned SessionDB at `path`."""
    if getattr(store, "persistence", None) is not None:
        return StoreDb(store.persistence)
    from hermes_state import SessionDB
    db = SessionDB(path)
    store._db = db
    return db
