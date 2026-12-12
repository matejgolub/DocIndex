from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from math import log
from pathlib import Path
import re
import sqlite3
import unicodedata

from readers import read_document


WORD_PATTERN = re.compile(r"[^\W_]+")
CONTEXT_LENGTH = 55

SCHEMA = """
BEGIN;
CREATE TABLE IF NOT EXISTS docindex_documents (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS docindex_parts (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES docindex_documents(id) ON DELETE CASCADE,
    number INTEGER,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS docindex_parts_document ON docindex_parts(document_id);
CREATE TABLE IF NOT EXISTS docindex_postings (
    part_id INTEGER NOT NULL REFERENCES docindex_parts(id) ON DELETE CASCADE,
    term TEXT NOT NULL,
    frequency INTEGER NOT NULL,
    PRIMARY KEY (part_id, term)
);
CREATE INDEX IF NOT EXISTS docindex_postings_term ON docindex_postings(term);
"""


@dataclass
class SearchResult:
    path: Path
    number: int | None
    snippet: str


def tokenize(text):
    normalized = unicodedata.normalize("NFC", text).casefold()
    return WORD_PATTERN.findall(normalized)


def build_index(database, documents):
    indexed = 0
    skipped = []
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(SCHEMA)
        connection.execute("DELETE FROM docindex_documents")
        for path in documents:
            try:
                parts = read_document(path)
            except UnicodeDecodeError:
                skipped.append((path, "Datoteka nije zapisana u UTF-8 formatu."))
                continue
            except (OSError, ValueError) as error:
                skipped.append((path, str(error)))
                continue

            document_id = connection.execute(
                "INSERT INTO docindex_documents (path) VALUES (?)",
                (str(path),),
            ).lastrowid
            for part in parts:
                part_id = connection.execute(
                    "INSERT INTO docindex_parts (document_id, number, text) VALUES (?, ?, ?)",
                    (document_id, part.number, part.text),
                ).lastrowid
                frequencies = Counter(tokenize(part.text))
                connection.executemany(
                    "INSERT INTO docindex_postings (part_id, term, frequency) VALUES (?, ?, ?)",
                    ((part_id, term, count) for term, count in frequencies.items()),
                )
            indexed += 1

        if not indexed and skipped:
            path, error = skipped[0]
            raise ValueError(f"Indeks nije izgrađen. Ne mogu pročitati {path}: {error}")

    return indexed, skipped


def make_snippet(text, terms):
    text = " ".join(unicodedata.normalize("NFC", text).split())
    matches = [
        match for match in WORD_PATTERN.finditer(text)
        if terms.intersection(tokenize(match.group()))
    ]
    if not matches:
        return text[:CONTEXT_LENGTH]

    start = max(0, matches[0].start() - CONTEXT_LENGTH)
    end = min(len(text), matches[0].end() + CONTEXT_LENGTH)
    pieces = ["…" if start else ""]
    cursor = start
    for match in matches:
        if match.end() > end:
            break
        pieces.extend((text[cursor:match.start()], f"[{match.group()}]"))
        cursor = match.end()
    pieces.append(text[cursor:end])
    if end < len(text):
        pieces.append("…")
    return "".join(pieces)


def inverse_document_frequencies(connection, terms, placeholders):
    total_documents = connection.execute("SELECT COUNT(*) FROM docindex_documents").fetchone()[0]
    rows = connection.execute(
        f"""
        SELECT postings.term, COUNT(DISTINCT parts.document_id)
        FROM docindex_postings AS postings
        JOIN docindex_parts AS parts ON parts.id = postings.part_id
        WHERE postings.term IN ({placeholders})
        GROUP BY postings.term
        """,
        terms,
    )
    return {
        term: log((total_documents + 1) / (document_frequency + 1)) + 1
        for term, document_frequency in rows
    }


def search_index(database, text_query, extension=None):
    terms = tuple(dict.fromkeys(tokenize(text_query)))
    if not terms:
        raise ValueError("Upiši barem jednu riječ za pretragu.")
    if not database.is_file():
        raise ValueError("Indeks ne postoji. Prvo pokreni naredbu index.")

    placeholders = ", ".join("?" for _ in terms)
    query = f"""
        WITH matches AS (
            SELECT postings.part_id, parts.document_id, postings.term, postings.frequency
            FROM docindex_postings AS postings
            JOIN docindex_parts AS parts ON parts.id = postings.part_id
            WHERE postings.term IN ({placeholders})
        ),
        matching_documents AS (
            SELECT document_id
            FROM matches
            GROUP BY document_id
            HAVING COUNT(DISTINCT term) = ?
        ),
        document_lengths AS (
            SELECT parts.document_id, SUM(postings.frequency) AS word_count
            FROM matching_documents
            JOIN docindex_parts AS parts USING (document_id)
            JOIN docindex_postings AS postings ON postings.part_id = parts.id
            GROUP BY parts.document_id
        )
        SELECT documents.path, parts.id, parts.number, parts.text,
               matches.term, matches.frequency, document_lengths.word_count
        FROM matches
        JOIN document_lengths USING (document_id)
        JOIN docindex_parts AS parts ON parts.id = matches.part_id
        JOIN docindex_documents AS documents ON documents.id = parts.document_id
    """
    parameters = [*terms, len(terms)]
    if extension is not None:
        query += " WHERE lower(substr(documents.path, ?)) = ?"
        parameters.extend((-len(extension), extension))
    query += " ORDER BY documents.path, parts.number, parts.id, matches.term"

    uri = database.resolve().as_uri() + "?mode=ro"
    scores = defaultdict(float)
    parts = {}
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("BEGIN")
        weights = inverse_document_frequencies(connection, terms, placeholders)
        if len(weights) < len(terms):
            return []
        for path, part_id, number, text, term, frequency, word_count in connection.execute(query, parameters):
            scores[path] += frequency / word_count * weights[term]
            if part_id not in parts:
                parts[part_id] = (path, number, text)

    query_terms = set(terms)
    ranked_parts = sorted(parts.values(), key=lambda part: (
        -scores[part[0]], part[0], part[1] or 0
    ))
    return [
        SearchResult(Path(path), number, make_snippet(text, query_terms))
        for path, number, text in ranked_parts
    ]
