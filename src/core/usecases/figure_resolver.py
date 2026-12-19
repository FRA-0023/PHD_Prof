import hashlib
import re
from pathlib import Path
from typing import Any, Optional, Tuple

from src.core.domain.models import Document, DocumentType, NotionTarget

FIGURE_PATTERN = re.compile(
    r'(?:'
    r'!?\[(?P<alt>[^\]]*)\]\(figure://(?:slide[_-]?|page[_-]?)?(?P<slide1>\d+)(?:\?crop=(?P<c1_ymin>[\d.]+),(?P<c1_xmin>[\d.]+),(?P<c1_ymax>[\d.]+),(?P<c1_xmax>[\d.]+))?\)'
    r'|'
    r'\(\s*figure://(?:slide[_-]?|page[_-]?)?(?P<slide2>\d+)(?:\?crop=(?P<c2_ymin>[\d.]+),(?P<c2_xmin>[\d.]+),(?P<c2_ymax>[\d.]+),(?P<c2_xmax>[\d.]+))?\s*\)'
    r'|'
    r'figure://(?:slide[_-]?|page[_-]?)?(?P<slide3>\d+)(?:\?crop=(?P<c3_ymin>[\d.]+),(?P<c3_xmin>[\d.]+),(?P<c3_ymax>[\d.]+),(?P<c3_xmax>[\d.]+))?'
    r')'
)


def resolve_canonical_slide_page(document: Document, page_num: int) -> int:
    """Resolves a logical slide number to a 1-based PDF page index."""
    target_path = getattr(document, "path", None) or getattr(document, "file_path", None)
    if not target_path or not target_path.exists() or target_path.suffix.lower() != ".pdf":
        return page_num

    try:
        import fitz
        with fitz.open(str(target_path)) as doc:
            total_pages = len(doc)
            needs_fallback = False
            if page_num < 1 or page_num > total_pages:
                needs_fallback = True
            else:
                p = doc[page_num - 1]
                has_visuals = len(p.get_images()) > 0 or len(p.get_drawings()) > 10
                if not has_visuals:
                    needs_fallback = True

            if needs_fallback:
                for idx, page in enumerate(doc):
                    lines = [line.strip() for line in page.get_text().splitlines() if line.strip()]
                    if lines:
                        for candidate in lines[-3:]:
                            if candidate.isdigit() and int(candidate) == page_num:
                                return idx + 1
    except Exception:
        pass
    return page_num


def process_figures(
    markdown_text: str,
    document: Document,
    target: NotionTarget,
    visual_extractor: Optional[Any],
    image_host_client: Optional[Any],
    figures_dir: Path,
) -> str:
    """Replaces figure://slide_N markers with hosted image URLs as standalone Markdown blocks."""

    def parse_figure_match(m: re.Match) -> Tuple[str, int, Optional[Tuple[float, float, float, float]]]:
        alt = m.group("alt")
        slide = m.group("slide1") or m.group("slide2") or m.group("slide3")
        page_num = int(slide)

        ymin = m.group("c1_ymin") or m.group("c2_ymin") or m.group("c3_ymin")
        xmin = m.group("c1_xmin") or m.group("c2_xmin") or m.group("c3_xmin")
        ymax = m.group("c1_ymax") or m.group("c2_ymax") or m.group("c3_ymax")
        xmax = m.group("c1_xmax") or m.group("c2_xmax") or m.group("c3_xmax")

        crop_box = None
        if ymin and xmin and ymax and xmax:
            try:
                crop_box = (float(ymin), float(xmin), float(ymax), float(xmax))
            except ValueError:
                crop_box = None

        if not alt or not alt.strip():
            alt = f"Figura slide {page_num}"

        return alt.strip(), page_num, crop_box

    def resolve_figure_url(page_num: int, crop_box: Optional[Tuple[float, float, float, float]]) -> Optional[str]:
        if not visual_extractor or not image_host_client:
            return None

        page_num = resolve_canonical_slide_page(document, page_num)
        if document.doc_type == DocumentType.SLIDES:
            crop_box = None

        crop_sig = f"{crop_box}" if crop_box else "full"
        raw_sig = f"{document.file_hash}_{page_num}_{crop_sig}"
        img_id = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:16]

        course_slug = target.course_name.lower().replace(" ", "_").replace("/", "-")
        remote_name = f"notion/universita/{course_slug}/{img_id}.png"

        verify_fn = getattr(type(image_host_client), "verify_url", None)

        if hasattr(image_host_client, "image_exists") and image_host_client.image_exists(remote_name):
            public_url = image_host_client.get_public_url(remote_name)
            if verify_fn is None or image_host_client.verify_url(public_url):
                print(f"    [Cloudflare R2] Figura {img_id[:8]}... già presente su storage — skip upload.")
                return public_url
            print(f"    [Cloudflare R2 Warning] URL esistente non raggiungibile ({public_url}). Rigenerazione e re-upload...")

        figures_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = figures_dir / f"{img_id}.png"

        try:
            if tmp_path.exists() and tmp_path.stat().st_size > 0:
                print(f"    [Local] Figura {img_id[:8]}... già presente in staging — skip rendering.")
            else:
                print(f"    [Local] Estrazione visiva {img_id[:8]}... da slide {page_num}")
                visual_extractor.extract_figure(document, page_num, crop_box, tmp_path)

            print(f"    [Cloudflare R2] Caricamento {remote_name}...")
            public_url = image_host_client.upload_image(tmp_path, remote_name)
            if verify_fn is not None and not image_host_client.verify_url(public_url):
                print(f"    [Cloudflare R2 Warning] Verifica post-upload fallita per {remote_name}. Nuovo tentativo...")
                public_url = image_host_client.upload_image(tmp_path, remote_name)
                if not image_host_client.verify_url(public_url):
                    print(f"    [Errore] URL figura non raggiungibile dopo re-upload: {public_url}")
                    return None
            return public_url
        except Exception as e:
            print(f"    [Errore] Fallita estrazione/caricamento figura slide {page_num}: {e}")
            return None

    lines = markdown_text.splitlines()
    processed_lines = []

    for line in lines:
        matches = list(FIGURE_PATTERN.finditer(line))
        if not matches:
            processed_lines.append(line)
            continue

        s = line.strip()
        if FIGURE_PATTERN.fullmatch(s):
            alt, page_num, crop_box = parse_figure_match(matches[0])
            url = resolve_figure_url(page_num, crop_box)
            if url:
                processed_lines.append(f"![]({url})")
            continue

        standalone_figures = []
        seen_slides = set()

        def inline_replacer(m: re.Match) -> str:
            alt, page_num, crop_box = parse_figure_match(m)
            if page_num not in seen_slides:
                url = resolve_figure_url(page_num, crop_box)
                if url:
                    seen_slides.add(page_num)
                    standalone_figures.append(url)
            return ""

        cleaned_line = FIGURE_PATTERN.sub(inline_replacer, line)
        cleaned_line = re.sub(r"\*?\*?\((?:slide|figura)\s*\d+\)\*?\*?", "", cleaned_line, flags=re.IGNORECASE)
        indent = len(cleaned_line) - len(cleaned_line.lstrip(" "))
        body = re.sub(r"[ \t]+", " ", cleaned_line.lstrip(" "))
        body = re.sub(r"\s+([,.;:!?])", r"\1", body)
        cleaned_line = (" " * indent) + body.rstrip()
        processed_lines.append(cleaned_line)

        for url in standalone_figures:
            processed_lines.append("")
            processed_lines.append(f"![]({url})")

    res = "\n".join(processed_lines)
    if markdown_text.endswith("\n"):
        res += "\n"
    return res
