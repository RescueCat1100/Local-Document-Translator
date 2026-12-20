import hashlib
import json
import sqlite3
from pathlib import Path


class SQLiteTranslationCache:
    def __init__(self, db_path, settings, prepare_prompt):
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        self.settings = json.dumps(
            settings, sort_keys=True, ensure_ascii=False
        )
        self.prepare_prompt = prepare_prompt
        self.hits = 0
        self.misses = 0

        # Autocommit: every successful translation is saved immediately.
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS translations (
                cache_key TEXT PRIMARY KEY,
                translation TEXT NOT NULL
            )
        """)

    def _key(self, text):
        payload = json.dumps(
            [self.settings, self.prepare_prompt(text)],
            ensure_ascii=False
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get(self, text, default=None):
        row = self.conn.execute(
            "SELECT translation FROM translations WHERE cache_key = ?",
            (self._key(text),)
        ).fetchone()

        if row is None:
            self.misses += 1
            return default

        self.hits += 1
        return row[0]

    def __setitem__(self, text, translation):
        if not isinstance(translation, str) or not translation.strip():
            raise ValueError("Cannot cache an empty translation")

        self.conn.execute("""
            INSERT INTO translations (cache_key, translation)
            VALUES (?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                translation = excluded.translation
        """, (self._key(text), translation))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.conn.close()
