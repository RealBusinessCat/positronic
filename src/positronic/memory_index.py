#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Idempotent SQLite FTS5/BM25 memory indexer and search CLI for Positronic.

Why this exists:
    As append-only memory grows, an agent needs fast keyword recall across all
    of its written knowledge, not just seed files and session entries. This
    module extends the harness's FTS5 index (same ``docs`` / ``docs_fts``
    schema, same file) with dream outputs, procedural skills, the curated
    active-rules sheet, and optional extra lesson notes, ranked with BM25.

Sources indexed:
    seed    <data>/memory/seed/*           immutable: insert-only, never modified
    entry   <data>/memory/entries/*.md     immutable: insert-only, never modified
    dream   <data>/dream/*.md              mutable: re-indexed only when sha256 changes
    skill   <data>/skills/*/SKILL.md       mutable: re-indexed only when sha256 changes
    rules   <data>/memory/active-rules.md  mutable: re-indexed only when sha256 changes
    lesson  <extra notes dir>/*.md         mutable: optional, POSITRONIC_EXTRA_NOTES_DIR

Append-only guarantee: seed and entry files are only read, never written, and
their index rows are never updated or deleted.

Security: every SQL statement uses bound ``?`` parameters. Search text is
tokenized into quoted words before it reaches FTS5 MATCH, so FTS query syntax
cannot be injected. The harness imports this module from the installed package
only; it never loads Python code from the runtime data directory.

Environment variables:
    POSITRONIC_DATA_DIR / AGENT_DATA_DIR  Data directory (default ./data)
    POSITRONIC_EXTRA_NOTES_DIR            Optional directory of extra *.md lesson notes
    AGENT_TIMEZONE                        IANA timezone for index timestamps (default UTC)
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
from pathlib import Path
from typing import Any

VERSION = "1.0.0"

DATA_ROOT = Path(os.environ.get("POSITRONIC_DATA_DIR") or os.environ.get("AGENT_DATA_DIR") or "./data")
MEM_DIR = DATA_ROOT / "memory"
DB_PATH = MEM_DIR / "index.sqlite"
SEED_DIR = MEM_DIR / "seed"
ENTRIES_DIR = MEM_DIR / "entries"
DREAM_DIR = DATA_ROOT / "dream"
SKILLS_DIR = DATA_ROOT / "skills"
EXTRA_NOTES_DIR = Path(os.environ["POSITRONIC_EXTRA_NOTES_DIR"]) if os.environ.get("POSITRONIC_EXTRA_NOTES_DIR") else None
try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo(os.environ.get("AGENT_TIMEZONE", "UTC"))
except Exception:  # unknown timezone name: fall back to UTC
    ET = dt.timezone.utc


def _title_of(name: str, body: str) -> str:
    for line in body.splitlines()[:25]:
        s = line.strip()
        if s.startswith("#"):
            return s.lstrip("#").strip()[:200]
    return name


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS docs (
          id INTEGER PRIMARY KEY,
          doc_id TEXT UNIQUE NOT NULL,
          source TEXT NOT NULL,
          title TEXT,
          created TEXT,
          session TEXT,
          sha256 TEXT,
          body TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
          title, body, content='docs', content_rowid='id', tokenize='porter unicode61'
        );
        CREATE TRIGGER IF NOT EXISTS docs_ai AFTER INSERT ON docs BEGIN
          INSERT INTO docs_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
        END;
        CREATE TRIGGER IF NOT EXISTS docs_ad AFTER DELETE ON docs BEGIN
          INSERT INTO docs_fts(docs_fts, rowid, title, body) VALUES('delete', old.id, old.title, old.body);
        END;
        CREATE TRIGGER IF NOT EXISTS docs_au AFTER UPDATE ON docs BEGIN
          INSERT INTO docs_fts(docs_fts, rowid, title, body) VALUES('delete', old.id, old.title, old.body);
          INSERT INTO docs_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
        END;
        """
    )


MAX_DOC_BYTES = 2 * 1024 * 1024  # files larger than this are not indexed


def _read_bounded(path: Path) -> bytes | None:
    """Read a regular, non-symlink file of at most MAX_DOC_BYTES; None if it must be skipped."""
    try:
        if path.is_symlink():
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_DOC_BYTES:
            return None
        with os.fdopen(fd, "rb") as f:
            fd = -1
            return f.read(MAX_DOC_BYTES + 1)[:MAX_DOC_BYTES] if st.st_size <= MAX_DOC_BYTES else None
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _ensure_private_db(db_path: Path) -> None:
    """Create the index DB with mode 0600 and tighten it if group/other bits are set."""
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    except FileExistsError:
        pass
    except OSError:
        return
    try:
        if db_path.stat().st_mode & 0o077:
            os.chmod(db_path, 0o600)
    except OSError:
        pass


def _upsert_doc(
    conn: sqlite3.Connection,
    doc_id: str,
    source: str,
    path: Path,
    mutable: bool = False,
) -> str:
    """Return 'added', 'updated', or 'unchanged'."""
    raw = _read_bounded(path)
    if raw is None:
        return "unchanged"
    sha = hashlib.sha256(raw).hexdigest()
    row = conn.execute("SELECT id, sha256 FROM docs WHERE doc_id = ?", (doc_id,)).fetchone()
    if row is not None:
        if not mutable or row[1] == sha:
            return "unchanged"
        body = raw.decode("utf-8", "replace")
        created = dt.datetime.fromtimestamp(path.stat().st_mtime, ET).isoformat(timespec="seconds")
        title = _title_of(path.name, body)
        conn.execute(
            "UPDATE docs SET title=?, created=?, sha256=?, body=? WHERE doc_id=?",
            (title, created, sha, body, doc_id),
        )
        return "updated"

    body = raw.decode("utf-8", "replace")
    if path.suffix == ".json":
        try:
            body = json.dumps(json.loads(raw), indent=1, ensure_ascii=False)
        except Exception:
            pass
    created = dt.datetime.fromtimestamp(path.stat().st_mtime, ET).isoformat(timespec="seconds")
    title = _title_of(path.name, body)
    try:
        conn.execute(
            "INSERT INTO docs(doc_id, source, title, created, session, sha256, body) VALUES (?,?,?,?,?,?,?)",
            (doc_id, source, title, created, None, sha, body),
        )
        return "added"
    except sqlite3.IntegrityError:
        return "unchanged"


def sync_index(db_path: Path = DB_PATH, include_immutable: bool = True) -> dict[str, int]:
    """Idempotently sync seed, entry, dream, lesson, and skill documents into FTS5."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_private_db(Path(db_path))
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    counts = {"added": 0, "updated": 0, "unchanged": 0}

    def _tally(res: str) -> None:
        counts[res] = counts.get(res, 0) + 1

    if include_immutable:
        if SEED_DIR.is_dir():
            for p in sorted(SEED_DIR.iterdir()):
                if p.is_file() and p.name != "MANIFEST.sha256":
                    _tally(_upsert_doc(conn, f"seed/{p.name}", "seed", p, mutable=False))
        if ENTRIES_DIR.is_dir():
            for p in sorted(ENTRIES_DIR.iterdir()):
                if p.is_file() and p.suffix == ".md":
                    _tally(_upsert_doc(conn, f"entries/{p.name}", "entry", p, mutable=False))

    if DREAM_DIR.is_dir():
        for p in sorted(DREAM_DIR.iterdir()):
            if p.is_file() and p.suffix == ".md" and ".failed-" not in p.name and p.name != "README.md":
                _tally(_upsert_doc(conn, f"dream/{p.name}", "dream", p, mutable=True))

    if EXTRA_NOTES_DIR is not None and EXTRA_NOTES_DIR.is_dir():
        for p in sorted(EXTRA_NOTES_DIR.glob("*.md")):
            if p.is_file():
                _tally(_upsert_doc(conn, f"lesson/{p.name}", "lesson", p, mutable=True))

    if SKILLS_DIR.is_dir():
        for child in sorted(SKILLS_DIR.iterdir()):
            p = child / "SKILL.md"
            if child.is_dir() and p.is_file():
                _tally(_upsert_doc(conn, f"skill/{child.name}", "skill", p, mutable=True))

    active_rules = MEM_DIR / "active-rules.md"
    if active_rules.is_file():
        _tally(_upsert_doc(conn, "rules/active-rules.md", "rules", active_rules, mutable=True))

    conn.commit()
    conn.close()
    return counts


def fts_query(q: str) -> str:
    words = re.findall(r"[A-Za-z0-9_]{2,}", q or "")
    stop = {
        "the", "and", "for", "you", "your", "what", "that", "this", "with",
        "are", "was", "about", "have", "from", "can", "how", "did", "does",
    }
    words = [w for w in words if w.lower() not in stop][:16]
    return " OR ".join(f'"{w}"' for w in words)


def search_memory(
    query: str,
    limit: int = 8,
    source: str | None = None,
    db_path: Path = DB_PATH,
) -> list[dict[str, Any]]:
    fq = fts_query(query)
    if not fq:
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        sql = (
            "SELECT d.doc_id, d.source, d.title, d.created, "
            "snippet(docs_fts, 1, '[', ']', ' ... ', 24) AS snippet, "
            "bm25(docs_fts) AS rank "
            "FROM docs_fts JOIN docs d ON d.id = docs_fts.rowid "
            "WHERE docs_fts MATCH ?"
        )
        args: list[Any] = [fq]
        if source:
            sql += " AND d.source = ?"
            args.append(source)
        sql += " ORDER BY rank LIMIT ?"
        args.append(max(1, min(int(limit), 50)))
        rows = [dict(r) for r in conn.execute(sql, args)]
        return rows
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def stats(db_path: Path = DB_PATH) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    try:
        by_src = dict(conn.execute("SELECT source, COUNT(*) FROM docs GROUP BY source ORDER BY source").fetchall())
        total = sum(by_src.values())
        return {"db_path": str(db_path), "total_docs": total, "by_source": by_src}
    finally:
        conn.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="positronic.memory_index",
        description="Idempotent SQLite FTS5/BM25 indexer & search tool for Positronic memory.",
    )
    ap.add_argument("--db", default=str(DB_PATH), help=f"SQLite DB path (default {DB_PATH})")
    ap.add_argument("--sync", action="store_true", help="sync seed, entries, dreams, lessons, skills, and active rules")
    ap.add_argument("--query", default=None, help="run an FTS5/BM25 search query")
    ap.add_argument("--source", default=None, help="filter search by source (seed|entry|dream|lesson|skill|rules)")
    ap.add_argument("--limit", type=int, default=8, help="max search results (1-50, default 8)")
    ap.add_argument("--stats", action="store_true", help="print index document counts by source")
    ap.add_argument("--json", action="store_true", help="JSON output")
    ap.add_argument("--version", action="version", version=VERSION)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    db_path = Path(args.db)

    if args.sync:
        t0 = time.monotonic()
        res = sync_index(db_path=db_path)
        res["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
        print(json.dumps(res, indent=2))

    if args.stats:
        print(json.dumps(stats(db_path=db_path), indent=2))

    if args.query:
        t0 = time.monotonic()
        hits = search_memory(args.query, limit=args.limit, source=args.source, db_path=db_path)
        ms = round((time.monotonic() - t0) * 1000.0, 2)
        if args.json:
            print(json.dumps({"query": args.query, "elapsed_ms": ms, "hits": hits}, indent=2, ensure_ascii=False))
        else:
            print(f"Query: {args.query!r} ({len(hits)} hits in {ms} ms)")
            for h in hits:
                print(f"  [{h['source']}] {h['doc_id']} (bm25={h['rank']:.2f}) — {h['title']}")
                print(f"    {h['snippet']}")

    if not (args.sync or args.stats or args.query):
        print("Use --help to see options.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
