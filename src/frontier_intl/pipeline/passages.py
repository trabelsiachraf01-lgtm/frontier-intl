"""Split a long document into passages and search them with BM25.

Lexical search, not embeddings: the extractor's queries are the names, numbers and terms it
just read in the summary ("GPT-5.2 pricing", "Blackwell", "OAuth"), which is what exact
term matching is good at. It needs no index on disk, no model and no service, and it is
computed per document in milliseconds.

Passages keep the document's own words. A quote the model copies from one is found in the full
text by the quote check, because both sides are compared with whitespace collapsed.
"""

import math
import re
from collections import Counter

PASSAGE_CHARS = 1200
TOKEN = re.compile(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*")  # keeps "gpt-5.2", "v4.1" and "3.5" whole
K1, B = 1.5, 0.75


def tokens(text: str) -> list[str]:
    return TOKEN.findall(text.casefold())


def sentence_pieces(paragraph: str, size: int) -> list[str]:
    """A paragraph longer than a passage (a transcript turn), cut at sentence ends."""
    pieces = []
    while len(paragraph) > size:
        cut = paragraph.rfind(". ", 0, size)
        cut = size if cut < size // 2 else cut + 1
        pieces.append(paragraph[:cut].strip())
        paragraph = paragraph[cut:].strip()
    return [*pieces, paragraph] if paragraph else pieces


def split_passages(text: str, size: int = PASSAGE_CHARS) -> list[str]:
    """Consecutive lines packed into passages of about `size` characters."""
    passages, current = [], ""
    for line in (line.strip() for line in text.split("\n")):
        for piece in sentence_pieces(line, size) if line else []:
            if current and len(current) + len(piece) + 1 > size:
                passages.append(current)
                current = piece
            else:
                current = f"{current}\n{piece}" if current else piece
    return [*passages, current] if current else passages


class PassageIndex:
    def __init__(self, text: str):
        self.passages = split_passages(text)
        self._counts = [Counter(tokens(passage)) for passage in self.passages]
        self._lengths = [sum(counts.values()) for counts in self._counts]
        self._average = sum(self._lengths) / len(self._lengths) if self._lengths else 0.0
        self._document_frequency = Counter(term for counts in self._counts for term in counts)

    def search(self, query: str, k: int = 4) -> list[int]:
        """Indices of the best-matching passages, best first; none if nothing matches."""
        total = len(self.passages)
        scores = []
        for index, counts in enumerate(self._counts):
            score = 0.0
            for term in set(tokens(query)):
                frequency = counts.get(term, 0)
                if not frequency:
                    continue
                df = self._document_frequency[term]
                idf = math.log(1 + (total - df + 0.5) / (df + 0.5))
                norm = K1 * (1 - B + B * self._lengths[index] / (self._average or 1))
                score += idf * frequency * (K1 + 1) / (frequency + norm)
            if score > 0:
                scores.append((score, index))
        return [index for _, index in sorted(scores, key=lambda pair: (-pair[0], pair[1]))[:k]]

    def render(self, indices: list[int]) -> str:
        return "\n\n".join(f"[passage {index}]\n{self.passages[index]}" for index in indices)
