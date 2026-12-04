from pipeline.verify import (check_completeness, check_quality, series_for, version_key,
                             verify_documents)
from pipeline.models import Document, Page


def doc(text: str, name: str = "a.md") -> Document:
    return Document(name, "2026", False, [Page(name, 1, text)])


def test_series_and_versions():
    assert series_for({"file": "fee-structure-page-2027.html"}) == "fee-structure-page"
    assert series_for({"file": "undergraduate-academic-rules-aug-2023.pdf"}) == "undergraduate-academic-rules"
    assert version_key("2026-06") > version_key("2026") > version_key("2023-08")


def test_quality_and_completeness():
    assert not check_quality(None, "boom").ok
    assert not check_quality(doc("x " * 5), None).ok
    assert check_quality(doc("The student must pass. " * 20), None).ok
    entry = {"file": "a.md", "name": "A", "url": "u", "doc_version": "1"}
    assert check_completeness(entry, doc("Done."), 5, "h").ok
    assert not check_completeness({"file": "a.md"}, doc("Done."), 5, "h").ok
    assert not check_completeness(entry, doc("This stops in the mid"), 5, "h").ok


def test_exact_duplicate():
    text = "Students must register every semester before the deadline. " * 10
    docs = [({"file": n, "name": n, "url": "u", "doc_version": "1"}, doc(text, n), None, text.encode())
            for n in ("a.md", "b.md")]
    verdicts, _ = verify_documents(docs, [], lambda texts: [[1.0, 0.0] for _ in texts])
    assert verdicts[0].decision == "accept" and verdicts[1].decision == "quarantine"
