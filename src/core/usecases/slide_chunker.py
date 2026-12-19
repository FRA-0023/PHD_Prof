import math
import re
from pathlib import Path
from typing import List, Tuple

_BOILERPLATE_TOPICS = {
    "session schedule",
    "course overview",
    "session structure",
    "session relevance",
    "agenda",
    "outline",
    "questions",
    "thank you",
}

_TOPIC_STOPWORDS = {
    "is", "in", "on", "to", "of", "at", "by", "as", "an", "or", "it",
    "what", "the", "and", "for", "with", "from", "into", "part",
    "example", "case", "overview", "basics", "tools", "using",
    "session", "introduction", "data", "big", "how", "why",
}


def partition_slides_by_character_budget(
    slide_char_counts: List[int],
    max_chunk_chars: int,
) -> List[Tuple[int, int]]:
    """Partitions contiguous slides into character-balanced 1-based ranges."""
    total_slides = len(slide_char_counts)
    if total_slides <= 1:
        return [(1, total_slides)]

    total_chars = sum(slide_char_counts)
    if total_chars == 0:
        half = math.ceil(total_slides / 2)
        return [(1, half), (half + 1, total_slides)]

    num_chunks = max(2, math.ceil(total_chars / max_chunk_chars))
    num_chunks = min(num_chunks, total_slides)
    target_per_chunk = total_chars / num_chunks

    chunk_ranges: List[Tuple[int, int]] = []
    current_start = 1
    current_chars = 0

    for slide_idx, count in enumerate(slide_char_counts):
        slide_num = slide_idx + 1
        current_chars += count
        remaining_slides = total_slides - slide_num
        chunks_left = num_chunks - len(chunk_ranges)

        must_cut = remaining_slides == chunks_left - 1
        reached_target = current_chars >= target_per_chunk and remaining_slides >= (chunks_left - 1)

        if chunks_left > 1 and (reached_target or must_cut):
            if must_cut:
                chunk_ranges.append((current_start, slide_num))
                current_start = slide_num + 1
                current_chars = 0
            else:
                prev_diff = abs((current_chars - count) - target_per_chunk)
                curr_diff = abs(current_chars - target_per_chunk)
                if prev_diff < curr_diff and (slide_num - 1) >= current_start and (total_slides - (slide_num - 1)) >= chunks_left:
                    chunk_ranges.append((current_start, slide_num - 1))
                    current_start = slide_num
                    current_chars = count
                else:
                    chunk_ranges.append((current_start, slide_num))
                    current_start = slide_num + 1
                    current_chars = 0

    chunk_ranges.append((current_start, total_slides))
    return chunk_ranges


def extract_chunk_symbolic_anchor(notes_markdown: str) -> str:
    """Extracts recent H2/H3 headers and equations as a compact continuity anchor."""
    if not notes_markdown or not notes_markdown.strip():
        return ""

    headers = []
    for line in notes_markdown.splitlines():
        line_str = line.strip()
        if line_str.startswith("## ") or line_str.startswith("### "):
            clean_title = re.sub(r"^#{2,3}\s*([^\w\s]+\s*)?", "", line_str).strip()
            if clean_title and clean_title not in headers and not clean_title.lower().startswith("references"):
                headers.append(clean_title)

    eq_pattern = re.compile(r"\$\$([^\$]+)\$\$")
    equations = []
    for match in eq_pattern.finditer(notes_markdown):
        eq = match.group(1).strip()
        eq_clean = " ".join(eq.split())
        if eq_clean and eq_clean not in equations and len(eq_clean) <= 120:
            equations.append(eq_clean)

    lines = []
    if headers:
        lines.append(f"- Established Models/Topics: {', '.join(headers[-6:])}")
    if equations:
        eqs_formatted = " | ".join(f"${e}$" for e in equations[-4:])
        lines.append(f"- Active Parameter Formulations: {eqs_formatted}")

    return "\n".join(lines)


def slice_pdf_pages(input_path: Path, pages: List[int], output_path: Path) -> None:
    """Extracts 1-based page numbers from input_path into output_path."""
    import fitz
    with fitz.open(str(input_path)) as doc, fitz.open() as new_doc:
        for p in pages:
            new_doc.insert_pdf(doc, from_page=p - 1, to_page=p - 1)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        new_doc.save(str(output_path))


def extract_slide_topics(source_pdf: Path, start_p: int, end_p: int) -> List[Tuple[int, str]]:
    """Extracts deduplicated slide topic headers in [start_p, end_p] from a PDF."""
    if not source_pdf or not source_pdf.exists() or source_pdf.suffix.lower() != ".pdf":
        return []

    topics: List[Tuple[int, str]] = []
    last_norm = ""

    try:
        import fitz
        with fitz.open(str(source_pdf)) as doc:
            total = len(doc)
            for p in range(max(1, start_p), min(end_p, total) + 1):
                lines = [line.strip() for line in doc[p - 1].get_text().splitlines() if line.strip()]
                chosen = ""
                for line in lines:
                    cleaned = " ".join(line.split()).strip(" :-|•")
                    if len(cleaned) < 3 or cleaned.isdigit():
                        continue
                    norm = cleaned.lower()
                    if any(norm.startswith(bp) for bp in _BOILERPLATE_TOPICS):
                        continue
                    chosen = cleaned[:80]
                    break
                if chosen:
                    norm_chosen = chosen.lower()
                    if norm_chosen != last_norm:
                        topics.append((p, chosen))
                        last_norm = norm_chosen
    except Exception:
        return []

    return topics


def evaluate_topic_coverage(
    topics: List[Tuple[int, str]],
    generated_markdown: str,
) -> Tuple[float, List[Tuple[int, str]]]:
    """Checks what fraction of extracted slide topics appear in the generated markdown."""
    if not topics:
        return 1.0, []

    text_lower = (generated_markdown or "").lower()
    missing: List[Tuple[int, str]] = []

    for slide_num, title in topics:
        tokens = [
            tok for tok in re.findall(r"[a-z0-9]{2,}", title.lower())
            if tok not in _TOPIC_STOPWORDS
        ]
        if not tokens:
            continue
        matched = any(
            (tok in text_lower) or (len(tok) >= 5 and tok[:4] in text_lower)
            for tok in tokens
        )
        if not matched:
            missing.append((slide_num, title))

    covered = len(topics) - len(missing)
    return covered / len(topics), missing
