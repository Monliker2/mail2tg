import sqlite3

from app.db.migrate import migrate_additive


def test_existing_routes_gain_nullable_topic_id(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE routes (id INTEGER PRIMARY KEY, mailbox_id INTEGER, chat_id INTEGER)")
        conn.execute("INSERT INTO routes VALUES (1, 7, -100123)")
    for _ in range(2):
        migrate_additive(f"sqlite:///{path}")
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM routes").fetchall() == [(1, 7, -100123, None)]
