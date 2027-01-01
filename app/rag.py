"""Chat with your own documents: split, embed, store, search."""
import asyncio
import hashlib
import io
import math
import re
from array import array

from fastapi import APIRouter, HTTPException, UploadFile
from pydantic import Field
from pypdf import PdfReader
from pypdf.errors import DependencyError, PyPdfError

from app import db
from app.llm import embed
from app.tools import Args, tool

router = APIRouter()
MAX_BYTES = 20_000_000

db.setup("""
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, sha TEXT NOT NULL UNIQUE, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
  id INTEGER PRIMARY KEY, text TEXT NOT NULL, vector BLOB NOT NULL,
  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_words USING fts5(text);
CREATE TRIGGER IF NOT EXISTS chunk_added AFTER INSERT ON chunks BEGIN
  INSERT INTO chunk_words (rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunk_removed AFTER DELETE ON chunks BEGIN
  DELETE FROM chunk_words WHERE rowid = old.id;
END;
""")


def pack(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def unpack(blob: bytes) -> array:
    return array("f", blob)


def split(text: str, size: int = 1200, overlap: int = 200) -> list[str]:
    """Cut text into overlapping pieces, preferring paragraph and sentence ends."""
    text = re.sub(r"\n{3,}", "\n\n", text.replace("\x00", "")).strip()
    pieces, start = [], 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            for mark in ("\n\n", "\n", ". ", " "):
                cut = text.rfind(mark, start + size // 2, end)
                if cut != -1:
                    end = cut + len(mark)
                    break
        if piece := text[start:end].strip():
            pieces.append(piece)
        if end >= len(text):
            break
        start = max(end - overlap, start + size // 4)  # always move forward
    return pieces


def read_text(name: str, data: bytes) -> str:
    if name.lower().endswith(".pdf") and data.startswith(b"%PDF-"):
        try:
            return "\n\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
        except (PyPdfError, DependencyError):
            raise ValueError("That PDF is damaged or locked with a password.") from None
    if name.lower().endswith((".txt", ".md")):
        return data.decode("utf-8", errors="replace")
    raise ValueError("Only .pdf, .txt and .md files are supported.")


async def ingest(name: str, data: bytes) -> int:
    sha = hashlib.sha256(data).hexdigest()
    if db.rows("SELECT 1 FROM documents WHERE sha = ?", sha):
        raise ValueError("That file is already in the library.")
    pieces = split(await asyncio.to_thread(read_text, name, data))
    if not pieces:
        raise ValueError("No text found. A scanned PDF needs OCR first.")
    vectors = []
    for i in range(0, len(pieces), 32):
        vectors += await embed([f"title: {name} | text: {p}" for p in pieces[i:i + 32]])
    with db.connect() as con:
        doc_id = con.execute("INSERT INTO documents (name, sha, created) VALUES (?, ?, ?)",
                             (name, sha, db.now())).lastrowid
        con.executemany("INSERT INTO chunks (doc_id, text, vector) VALUES (?, ?, ?)",
                        [(doc_id, p, pack(v)) for p, v in zip(pieces, vectors)])
    return len(pieces)


async def search(query: str, k: int = 5) -> list[dict]:
    """Search by meaning and by words, then merge the two rankings."""
    [vector] = await embed([f"task: search result | query: {query}"])
    scored = [(math.sumprod(vector, unpack(c["vector"])), c["id"])
              for c in db.rows("SELECT id, vector FROM chunks")]
    by_meaning = [chunk_id for _, chunk_id in sorted(scored, reverse=True)[:20]]

    words = " OR ".join(f'"{w}"' for w in re.findall(r"\w+", query))
    by_words = [r["rowid"] for r in db.rows(
        "SELECT rowid FROM chunk_words WHERE chunk_words MATCH ? ORDER BY rank LIMIT 20",
        words)] if words else []

    points: dict[int, float] = {}
    for ranking in (by_meaning, by_words):
        for rank, chunk_id in enumerate(ranking):
            points[chunk_id] = points.get(chunk_id, 0) + 1 / (60 + rank)
    best = sorted(points, key=points.get, reverse=True)[:k]
    marks = ",".join("?" * len(best))
    found = {r["id"]: r for r in db.rows(
        f"SELECT c.id, c.text, d.name FROM chunks c JOIN documents d ON d.id = c.doc_id"
        f" WHERE c.id IN ({marks})", *best)}
    return [found[i] for i in best]


class SearchArgs(Args):
    query: str = Field(min_length=2, max_length=300, description="What to look for, in plain words")


@tool(risk="read", untrusted=True)
async def search_documents(args: SearchArgs) -> str:
    """Search the user's own uploaded documents. Name the source file in your answer."""
    found = await search(args.query)
    if not found:
        return "Nothing found. The library may be empty."
    return "\n\n".join(f"[{f['name']}]\n{f['text']}" for f in found)


@router.get("/api/documents")
async def list_documents():
    return db.rows("SELECT d.id, d.name AS title, COUNT(c.id) || ' pieces' AS detail"
                   " FROM documents d JOIN chunks c ON c.doc_id = d.id GROUP BY d.id ORDER BY d.id DESC")


@router.post("/api/documents")
async def add_document(file: UploadFile):
    name = re.sub(r"[^\w .-]", "_", file.filename or "file").strip(" .")[-120:]
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "Files must be smaller than 20 MB.")
    try:
        return {"pieces": await ingest(name, data)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@router.delete("/api/documents/{doc_id}")
async def remove_document(doc_id: int):
    db.run("DELETE FROM documents WHERE id = ?", doc_id)
    return {"ok": True}
