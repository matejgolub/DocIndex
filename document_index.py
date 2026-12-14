from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from math import log
from pathlib import Path
import re
import sqlite3
import unicodedata

from query_fallback import find_corrections
from readers import read_document


WORD_PATTERN = re.compile(r"[^\W_]+")
QUERY_PATTERN = re.compile(r'"([^"]*)"|([^"\s]+)|(")')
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
CREATE TABLE IF NOT EXISTS docindex_positions (
    part_id INTEGER NOT NULL REFERENCES docindex_parts(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    term TEXT NOT NULL,
    PRIMARY KEY (part_id, position)
);
CREATE INDEX IF NOT EXISTS docindex_positions_term ON docindex_positions(term);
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
                words = tokenize(part.text)
                frequencies = Counter(words)
                connection.executemany(
                    "INSERT INTO docindex_postings (part_id, term, frequency) VALUES (?, ?, ?)",
                    ((part_id, term, count) for term, count in frequencies.items()),
                )
                connection.executemany(
                    "INSERT INTO docindex_positions (part_id, position, term) VALUES (?, ?, ?)",
                    ((part_id, position, term) for position, term in enumerate(words)),
                )
            indexed += 1

        if not indexed and skipped:
            path, error = skipped[0]
            raise ValueError(f"Indeks nije izgrađen. Ne mogu pročitati {path}: {error}")

    return indexed, skipped


def parse_query(text_query):
    groups = [[]]
    pending_operator = False
    for phrase, word, quote in QUERY_PATTERN.findall(text_query):
        if quote:
            raise ValueError("Navodnici u upitu nisu zatvoreni.")
        if word in {"AND", "OR"}:
            if not groups[-1] or pending_operator:
                raise ValueError("Operator AND ili OR mora stajati između dva pojma.")
            if word == "OR":
                groups.append([])
            pending_operator = True
            continue

        terms = tokenize(word or phrase)
        if not terms:
            if not word:
                raise ValueError("Fraza mora sadržavati barem jednu riječ.")
            continue
        if word:
            groups[-1].extend(((term,), False) for term in terms)
        else:
            groups[-1].append((tuple(terms), True))
        pending_operator = False

    if pending_operator:
        raise ValueError("Operator AND ili OR mora stajati između dva pojma.")
    if not groups[0]:
        raise ValueError("Upiši barem jednu riječ za pretragu.")
    return groups


def phrase_locations(connection, phrase):
    placeholders = ", ".join("(?, ?)" for _ in phrase)
    parameters = [value for pair in enumerate(phrase) for value in pair]
    rows = connection.execute(
        f"""
        WITH phrase_terms(offset, term) AS (VALUES {placeholders})
        SELECT positions.part_id, positions.position - phrase_terms.offset
        FROM phrase_terms
        JOIN docindex_positions AS positions ON positions.term = phrase_terms.term
        GROUP BY positions.part_id, positions.position - phrase_terms.offset
        HAVING COUNT(*) = ?
        """,
        [*parameters, len(phrase)],
    )
    locations = defaultdict(list)
    for part_id, start in rows:
        locations[part_id].append(start)
    return locations


def matching_clauses(parts, groups, phrases):
    term_parts = defaultdict(set)
    for part_id, (_, _, frequencies) in parts.items():
        for term in frequencies:
            term_parts[term].add(part_id)

    matches = defaultdict(set)
    for group in groups:
        group_matches = []
        for clause in group:
            part_ids = term_parts[clause[0]]
            if len(clause) > 1:
                part_ids = part_ids.intersection(phrases[clause])
            if not part_ids:
                break
            group_matches.append((clause, part_ids))
        else:
            for clause, part_ids in group_matches:
                for part_id in part_ids:
                    matches[part_id].add(clause)
    return matches


def make_snippet(text, terms, phrase_spans):
    text = " ".join(unicodedata.normalize("NFC", text).split())
    folded = text.casefold()
    words = list(WORD_PATTERN.finditer(folded))
    spans = {match.span() for match in words if match.group() in terms}
    for start, length in phrase_spans:
        spans.add((words[start].start(), words[start + length - 1].end()))
    if len(folded) != len(text):
        offsets = [position for position, char in enumerate(text) for _ in char.casefold()]
        spans = {(offsets[start], offsets[end - 1] + 1) for start, end in spans}
    matches = []
    for start, end in sorted(spans):
        if matches and start < matches[-1][1]:
            matches[-1] = (matches[-1][0], max(end, matches[-1][1]))
        else:
            matches.append((start, end))
    if not matches:
        return text[:CONTEXT_LENGTH]

    start = max(0, matches[0][0] - CONTEXT_LENGTH)
    end = min(len(text), matches[0][1] + CONTEXT_LENGTH)
    pieces = ["…" if start else ""]
    cursor = start
    for match_start, match_end in matches:
        if match_end > end:
            break
        pieces.extend((text[cursor:match_start], f"[{text[match_start:match_end]}]"))
        cursor = match_end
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


def indexed_terms(connection, extension, terms=None):
    query = "SELECT DISTINCT postings.term FROM docindex_postings AS postings"
    conditions = []
    parameters = []
    if extension is not None:
        query += """
            JOIN docindex_parts AS parts ON parts.id = postings.part_id
            JOIN docindex_documents AS documents ON documents.id = parts.document_id
        """
        conditions.append("lower(substr(documents.path, ?)) = ?")
        parameters.extend((-len(extension), extension))
    if terms is not None:
        placeholders = ", ".join("?" for _ in terms)
        conditions.append(f"postings.term IN ({placeholders})")
        parameters.extend(sorted(terms))
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    return {term for (term,) in connection.execute(query, parameters)}


def resolve_query(connection, groups, extension):
    words = {clause[0] for group in groups for clause, quoted in group
             if not quoted and clause[0].isalpha()}
    corrections = {}
    if words:
        missing = words - indexed_terms(connection, extension, words)
        if missing:
            corrections = find_corrections(missing, indexed_terms(connection, extension))
    return [
        [clause if quoted else (corrections.get(clause[0], clause[0]),)
         for clause, quoted in group]
        for group in groups
    ], corrections


def search_rows(connection, terms, extension):
    placeholders = ", ".join("?" for _ in terms)
    query = f"""
        WITH matches AS (
            SELECT postings.part_id, parts.document_id, postings.term, postings.frequency
            FROM docindex_postings AS postings
            JOIN docindex_parts AS parts ON parts.id = postings.part_id
            WHERE postings.term IN ({placeholders})
        ),
        document_lengths AS (
            SELECT parts.document_id, SUM(postings.frequency) AS word_count
            FROM (SELECT DISTINCT document_id FROM matches)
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
    parameters = list(terms)
    if extension is not None:
        query += " WHERE lower(substr(documents.path, ?)) = ?"
        parameters.extend((-len(extension), extension))
    return connection.execute(query, parameters)


def search_index(database, text_query, extension=None):
    parsed = parse_query(text_query)
    if not database.is_file():
        raise ValueError("Indeks ne postoji. Prvo pokreni naredbu index.")

    uri = database.resolve().as_uri() + "?mode=ro"
    documents = defaultdict(dict)
    lengths = {}
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("BEGIN")
        groups, corrections = resolve_query(connection, parsed, extension)
        clauses = {clause for group in groups for clause in group}
        terms = sorted({term for clause in clauses for term in clause})
        phrase_queries = {clause for clause in clauses if len(clause) > 1}
        if phrase_queries and not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'docindex_positions'"
        ).fetchone():
            raise ValueError("Za pretragu fraza prvo ponovno pokreni naredbu index.")
        phrases = {clause: phrase_locations(connection, clause) for clause in phrase_queries}
        placeholders = ", ".join("?" for _ in terms)
        weights = inverse_document_frequencies(connection, terms, placeholders)
        for path, part_id, number, text, term, frequency, word_count in search_rows(connection, terms, extension):
            parts = documents[path]
            if part_id not in parts:
                parts[part_id] = (number, text, {})
            parts[part_id][2][term] = frequency
            lengths[path] = word_count

    ranked_results = []
    for path, parts in documents.items():
        matches = matching_clauses(parts, groups, phrases)
        score = 0.0
        results = []
        for part_id in sorted(matches):
            matched = matches[part_id]
            number, text, frequencies = parts[part_id]
            scored_terms = {term for clause in matched for term in clause}
            score += sum(frequencies[term] * weights[term] for term in sorted(scored_terms))
            highlighted_terms = {clause[0] for clause in matched if len(clause) == 1}
            phrase_spans = [
                (start, len(clause))
                for clause in matched if len(clause) > 1
                for start in phrases[clause][part_id]
            ]
            results.append(SearchResult(Path(path), number, make_snippet(text, highlighted_terms, phrase_spans)))
        if results:
            ranked_results.append((score / lengths[path], path, results))

    ranked_results.sort(key=lambda result: (-result[0], result[1]))
    results = [
        hit
        for _, _, results in ranked_results
        for hit in sorted(results, key=lambda result: result.number or 0)
    ]
    return results, corrections
