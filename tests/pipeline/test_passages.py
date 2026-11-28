"""BM25 passages for long documents."""

from frontier_intl.pipeline.passages import PassageIndex, split_passages
from tests.helpers import TRANSCRIPT


def test_passages_keep_lines_whole_and_respect_the_size():
    text = "\n".join(f"Line {n} " + "word " * 30 for n in range(20))
    passages = split_passages(text, size=400)
    assert all(len(passage) <= 400 for passage in passages)
    assert " ".join(passages).split() == text.split()  # nothing lost or reordered


def test_an_overlong_line_is_cut_at_sentence_ends():
    line = "This is one sentence about GPUs. " * 100
    passages = split_passages(line, size=500)
    assert all(len(passage) <= 500 and passage.endswith(".") for passage in passages)


def test_bm25_ranks_the_passage_with_the_rare_terms_first():
    index = PassageIndex(TRANSCRIPT)
    (best, *_) = index.search("Claude context window")
    assert "10 million token" in index.passages[best]
    assert index.search("zzz-not-there") == []


def test_version_numbers_are_matched_whole():
    index = PassageIndex("We released gpt-5.2 today.\n\n" + "filler words here. " * 200 + "\n\nAlso gpt-4 news.")
    (best, *_) = index.search("gpt-5.2")
    assert "gpt-5.2" in index.passages[best]
