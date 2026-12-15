"""Pure search ranking and deduplication logic for Archivia."""
import re
import unicodedata


def normalize_text(text) -> str:
    if text is None:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    lowered = without_accents.lower()
    replaced = "".join(c if (c.isalnum() or c.isspace()) else " " for c in lowered)
    return " ".join(replaced.split())


def tokenize(text) -> list:
    tokens = normalize_text(text).split()
    filtered = [t for t in tokens if len(t) >= 2]
    return filtered if filtered else tokens


def extract_year(year_val) -> int:
    if year_val is None:
        return 0
    for match in re.findall(r"\d{4}", str(year_val)):
        year = int(match)
        if 1000 <= year <= 2099:
            return year
    return 0


def _isbn_candidates(book) -> list:
    if not isinstance(book, dict):
        return []
    values = []
    for field in ("isbn", "isbns"):
        raw = book.get(field)
        if not raw:
            continue
        if isinstance(raw, (list, tuple)):
            values.extend(str(v) for v in raw if v)
        else:
            values.append(str(raw))
    return values


def _clean_isbn(value) -> str:
    return re.sub(r"[-\s]", "", str(value or "")).upper()


def _author_known(book) -> bool:
    author = str(book.get("author") or "").strip()
    if not author:
        return False
    if author.lower() == "unknown author":
        return False
    return True


def relevance_score(book: dict, query: str) -> float:
    if not isinstance(book, dict):
        book = {}
    score = 0.0

    cleaned_query_isbn = _clean_isbn(query)
    isbn_pattern = r"(?:[0-9]{9}[0-9X]|[0-9]{13})"
    if cleaned_query_isbn and re.fullmatch(isbn_pattern, cleaned_query_isbn):
        for candidate in _isbn_candidates(book):
            if _clean_isbn(candidate) == cleaned_query_isbn:
                score += 120.0
                break
    elif cleaned_query_isbn:
        for candidate in _isbn_candidates(book):
            cleaned = _clean_isbn(candidate)
            if (
                cleaned
                and len(cleaned) in (10, 13)
                and re.fullmatch(isbn_pattern, cleaned)
                and cleaned in cleaned_query_isbn
            ):
                score += 120.0
                break

    query_norm = normalize_text(query)
    title_norm = normalize_text(book.get("title") or "")
    if query_norm and title_norm:
        if title_norm == query_norm:
            score += 100.0
        elif title_norm.startswith(query_norm):
            score += 70.0
        elif query_norm in title_norm:
            score += 55.0

    q_tokens = tokenize(query)
    if q_tokens:
        title_tokens = set(tokenize(book.get("title") or ""))
        matched_in_title = sum(1 for t in q_tokens if t in title_tokens)
        score += 45.0 * (matched_in_title / len(q_tokens))

        both_tokens = title_tokens | set(tokenize(book.get("author") or ""))
        matched_in_both = sum(1 for t in q_tokens if t in both_tokens)
        score += 25.0 * (matched_in_both / len(q_tokens))

    if book.get("downloadable"):
        score += 5.0
    if extract_year(book.get("year")):
        score += 2.0
    if _author_known(book):
        score += 1.0
    return float(score)


def sort_results(books: list, query: str, sort_by: str = "relevance") -> list:
    items = list(books or [])
    mode = str(sort_by or "relevance").lower()
    if mode == "newest":
        return sorted(
            items,
            key=lambda b: (
                -extract_year(b.get("year") if isinstance(b, dict) else None),
                -relevance_score(b, query),
                (b.get("title") or "").lower() if isinstance(b, dict) else "",
            ),
        )
    return sorted(
        items,
        key=lambda b: (
            -relevance_score(b, query),
            -extract_year(b.get("year") if isinstance(b, dict) else None),
            (b.get("title") or "").lower() if isinstance(b, dict) else "",
        ),
    )


def _quality(book) -> tuple:
    if not isinstance(book, dict):
        return (0, 0, 0)
    downloadable = 1 if book.get("downloadable") else 0
    has_year = 1 if extract_year(book.get("year")) else 0
    size_val = book.get("size_bytes")
    has_size = 0
    if isinstance(size_val, (int, float)) and size_val:
        has_size = 1
    elif book.get("size"):
        has_size = 1
    return (downloadable, has_year, has_size)


def dedupe_books(books: list) -> list:
    result = []
    index_by_key = {}
    for book in books or []:
        if not isinstance(book, dict):
            continue
        md5 = str(book.get("md5") or "").strip().lower()
        if md5:
            key = ("md5", md5)
        else:
            key = (
                normalize_text(book.get("title") or ""),
                normalize_text(book.get("author") or ""),
                str(book.get("extension") or "").upper(),
                book.get("source"),
            )
        if key not in index_by_key:
            index_by_key[key] = len(result)
            result.append(book)
        else:
            idx = index_by_key[key]
            if _quality(book) > _quality(result[idx]):
                result[idx] = book
    return result
