"""Persist edit authority before inference; never retarget a retried update."""
import hashlib
import json
from dataclasses import asdict

SCHEMA = '''CREATE TABLE IF NOT EXISTS edit_target_bindings (
    update_id INTEGER PRIMARY KEY REFERENCES inbox_updates(update_id),
    user_id INTEGER NOT NULL,
    source_hash TEXT NOT NULL,
    snapshot TEXT NOT NULL
)'''


def bind(db, update_id, user_id, text, snapshot, value):
    """Commit first target independently of later financial/outbox rollback."""
    encoded = json.dumps({'transaction': asdict(snapshot), 'value': value},
                         sort_keys=True, separators=(',', ':'))
    source_hash = hashlib.sha256(text.encode('utf-8')).hexdigest()
    with db.atomic():
        inbox = db._conn.execute(
            'SELECT status,user_id,payload FROM inbox_updates WHERE update_id=?',
            (update_id,)).fetchone()
        if inbox is None or inbox['status'] != 'pending' or inbox['user_id'] != user_id:
            return False
        message = json.loads(inbox['payload']).get('message', {})
        raw_text = message.get('text')
        if (not isinstance(raw_text, str) or raw_text.strip() != text
                or message.get('from', {}).get('id') != user_id
                or message.get('chat', {}).get('type') != 'private'
                or message.get('chat', {}).get('id') != user_id
                or snapshot.user_id != user_id):
            return False
        source_hash = hashlib.sha256(raw_text.encode('utf-8')).hexdigest()
        db._conn.execute(
            'INSERT OR IGNORE INTO edit_target_bindings '
            '(update_id,user_id,source_hash,snapshot) VALUES (?,?,?,?)',
            (update_id, user_id, source_hash, encoded))
        row = db._conn.execute(
            'SELECT user_id,source_hash,snapshot FROM edit_target_bindings WHERE update_id=?',
            (update_id,)).fetchone()
        return tuple(row) == (user_id, source_hash, encoded)
