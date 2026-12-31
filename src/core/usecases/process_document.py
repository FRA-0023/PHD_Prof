import hashlib
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.adapters.outbound.notion_block_builder import build_notion_blocks
from src.core.domain.models import (
    Document,
    DocumentType,
    GenerationMode,
    NotionTarget,
    ProcessingResult,
    SyncEntry,
    SyncStatus,
)
from src.core.domain.prompt_templates import get_artifacts_extraction_prompt
from src.core.usecases.figure_resolver import (
    process_figures,
    resolve_canonical_slide_page,
)
from src.core.usecases.slide_chunker import (
    evaluate_topic_coverage,
    extract_chunk_symbolic_anchor,
    extract_slide_topics,
    partition_slides_by_character_budget,
    slice_pdf_pages,
)
from src.ports.outbound.document_reader_port import IDocumentReader
from src.ports.outbound.llm_client_port import ILlmClient
from src.ports.outbound.notion_client_port import INotionClient
from src.ports.outbound.staging_storage_port import IStagingStorage
from src.ports.outbound.state_repository_port import IStateRepository
from src.ports.outbound.study_schema_exporter_port import IStudySchemaExporter


def compute_file_hash(file_path: Path) -> str:
    """Computes SHA-256 hash of a file on disk."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(8192):
            h.update(chunk)
    return h.hexdigest()

class ProcessDocumentUseCase:
    """
    Crash-Only ETL Pipeline Use Case.
    Orchestrates:
      1. Cryptographic state check (idempotency)
      2. Self-healing rollback of orphaned pages
      3. Decoupled extraction & LLM inference (staging disk cache)
      4. Safe loading into Notion with batching and state finalization
    """
    def __init__(
        self,
        readers: Dict[DocumentType, IDocumentReader],
        llm_client: ILlmClient,
        notion_client: INotionClient,
        state_repo: IStateRepository,
        staging_storage: IStagingStorage,
        visual_extractor: Optional[Any] = None,
        image_host_client: Optional[Any] = None,
        schema_exporter: Optional[IStudySchemaExporter] = None,
        split_threshold_chars: int = 25000,
        split_threshold_slides: Optional[int] = 35,
        block_builder: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
    ):
        self.readers = readers
        self.llm_client = llm_client
        self.notion_client = notion_client
        self.state_repo = state_repo
        self.staging_storage = staging_storage
        self.visual_extractor = visual_extractor
        self.image_host_client = image_host_client
        self.schema_exporter = schema_exporter
        self.split_threshold_chars = split_threshold_chars
        self.split_threshold_slides = split_threshold_slides
        self.block_builder = block_builder or build_notion_blocks

    def _staging_subdir(self, name: str) -> Path:
        getter = getattr(self.staging_storage, "get_subdir", None)
        if callable(getter):
            res = getter(name)
            if isinstance(res, Path):
                return res
        p = Path("staging") / name
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _staging_artifact(self, filename: str) -> Path:
        getter = getattr(self.staging_storage, "get_artifact_path", None)
        if callable(getter):
            res = getter(filename)
            if isinstance(res, Path):
                return res
        return Path("staging") / filename

    @staticmethod
    def _resolve_canonical_slide_page(document: Document, page_num: int) -> int:
        return resolve_canonical_slide_page(document, page_num)

    def _process_figures(self, markdown_text: str, document: Document, target: NotionTarget) -> str:
        return process_figures(
            markdown_text=markdown_text,
            document=document,
            target=target,
            visual_extractor=self.visual_extractor,
            image_host_client=self.image_host_client,
            figures_dir=self._staging_subdir("figures"),
        )

    def _calculate_payload_density(self, document: Document, payload: Any) -> int:
        """
        # ARCHITETTURA: Calcolo deterministico della densità testuale effettiva (Substance-Driven).
        # STATISTICA: Il numero grezzo di slide è un proxy fallace (es. 80 slide da 15 parole = 1.200 parole totali,
        # un volume leggero che non giustifica una seconda chiamata API né rischia saturazione output).
        # Calcoliamo i caratteri testuali reali estratti per misurare la reale complessità cognitiva.
        """
        if isinstance(payload, str):
            return len(payload.strip())

        if isinstance(payload, list):
            # Somma il testo da liste di stringhe o dal dual-payload PPTX [notes_markdown, uploaded_pdf]
            total_chars = sum(len(x.strip()) for x in payload if isinstance(x, str))
            if total_chars > 0:
                return total_chars

        # Per PDF caricati via File API (dove payload è genai_types.File), ispezioniamo il PDF locale con PyMuPDF (<20ms)
        if document.path.exists() and document.path.suffix.lower() == ".pdf":
            try:
                import fitz
                with fitz.open(document.path) as doc:
                    return sum(len(page.get_text().strip()) for page in doc)
            except Exception:
                pass

        return 0

    @staticmethod
    def _split_notes_and_artifacts(markdown_text: str) -> Tuple[str, str]:
        """
        # ARCHITETTURA: Scomposizione deterministica tra corpo del testo accademico
        # e schemi concettuali relazionali (Mermaid mindmap/flowchart, active recall, boundary matrix).
        """
        pattern = r"(?:\n|^)(?:---\s*\n)?(##\s*[^\n]*(?:Conceptual Architecture|Relational Graphs|Active Recall|Model Boundary)[\s\S]*)"
        m = re.search(pattern, markdown_text, re.IGNORECASE)
        if m:
            idx = m.start(1)
            notes = markdown_text[:idx].rstrip()
            notes = re.sub(r"\n---\s*$", "", notes).rstrip()
            artifacts = markdown_text[idx:].lstrip()
            return notes, artifacts
        return markdown_text.strip(), ""

    def _count_slides(self, document: Document) -> int:
        """
        # PERFORMANCE: Rilevamento istantaneo (<10ms) del conteggio totale slide.
        # Ispeziona PDF tramite PyMuPDF o PPTX tramite python-pptx / rendering staging.
        """
        if not document.path.exists():
            return 0

        ext = document.path.suffix.lower()
        if ext == ".pdf":
            try:
                import fitz
                with fitz.open(document.path) as doc_pdf:
                    return len(doc_pdf)
            except Exception:
                pass
        elif ext == ".pptx":
            try:
                from pptx import Presentation
                prs = Presentation(str(document.path))
                return len(prs.slides)
            except Exception:
                pass
        return 0

    def _get_slide_character_counts(self, document: Document) -> List[int]:
        """
        # PERFORMANCE: Estrazione rapida (<20ms) del volume testuale per singola slide.
        # STATISTICA: Consente la misurazione della densità informativa non uniforme lungo il mazzo,
        # separando slide sparse (titoli/separatori, <100 car) da slide dense (codice/formule, >1500 car).
        """
        if not document.path.exists():
            return []

        ext = document.path.suffix.lower()
        if ext == ".pdf":
            try:
                import fitz
                with fitz.open(document.path) as doc_pdf:
                    return [len(page.get_text().strip()) for page in doc_pdf]
            except Exception:
                pass
        elif ext == ".pptx":
            cached_pdf = self._staging_artifact(f"{document.file_hash}_slides.pdf")
            if cached_pdf.exists():
                try:
                    import fitz
                    with fitz.open(cached_pdf) as doc_pdf:
                        return [len(page.get_text().strip()) for page in doc_pdf]
                except Exception:
                    pass
            try:
                from pptx import Presentation
                prs = Presentation(str(document.path))
                counts: List[int] = []
                from src.adapters.outbound.document_readers.pptx_extractor import _iter_shapes_recursive
                for slide in prs.slides:
                    text_parts = []
                    for shape in _iter_shapes_recursive(slide.shapes):
                        if getattr(shape, "has_text_frame", False) and shape.text_frame:
                            text_parts.append(shape.text_frame.text)
                        elif getattr(shape, "has_table", False) and shape.table:
                            for row in shape.table.rows:
                                text_parts.extend(cell.text for cell in row.cells)
                    counts.append(len(" ".join(text_parts).strip()))
                return counts
            except Exception:
                pass
        return []

    def _partition_slides_by_character_budget(
        self,
        slide_char_counts: List[int],
        max_chunk_chars: int,
    ) -> List[Tuple[int, int]]:
        return partition_slides_by_character_budget(slide_char_counts, max_chunk_chars)

    @staticmethod
    def _extract_chunk_symbolic_anchor(notes_markdown: str) -> str:
        return extract_chunk_symbolic_anchor(notes_markdown)

    @staticmethod
    def _slice_pdf_pages(input_path: Path, pages: List[int], output_path: Path) -> None:
        slice_pdf_pages(input_path, pages, output_path)

    @staticmethod
    def _extract_slide_topics(source_pdf: Path, start_p: int, end_p: int) -> List[Tuple[int, str]]:
        return extract_slide_topics(source_pdf, start_p, end_p)

    @staticmethod
    def _evaluate_topic_coverage(
        topics: List[Tuple[int, str]],
        generated_markdown: str,
    ) -> Tuple[float, List[Tuple[int, str]]]:
        return evaluate_topic_coverage(topics, generated_markdown)

    def _run_chunk_with_quality_gate(
        self,
        reader: IDocumentReader,
        document: Document,
        source_pdf: Path,
        prompt: str,
        start_p: int,
        end_p: int,
        chunk_label: str,
        slide_char_counts: List[int],
        chunks_dir: Path,
        cumulative_anchor: str,
        is_first_chunk: bool,
        depth: int = 0,
    ) -> List[str]:
        """Generates notes for a slide range and splits once if topic coverage falls below 60%."""
        chunk_chars = sum(slide_char_counts[start_p - 1:end_p]) if slide_char_counts else 0
        print(f"    [LLM Chunk {chunk_label}] Generazione note per slide {start_p}-{end_p} ({chunk_chars} caratteri)...")
        chunk_pdf = chunks_dir / f"{document.file_hash}_chunk_{chunk_label.replace('/', '_')}_{start_p}_{end_p}.pdf"

        if not chunk_pdf.exists() or chunk_pdf.stat().st_size == 0:
            self._slice_pdf_pages(source_pdf, list(range(start_p, end_p + 1)), chunk_pdf)

        chunk_doc = Document(
            path=chunk_pdf,
            file_hash=f"{document.file_hash}_c{chunk_label.replace('/', '_')}_{start_p}_{end_p}",
            doc_type=DocumentType.SLIDES,
        )
        chunk_payload = reader.read(chunk_doc)
        topics = self._extract_slide_topics(source_pdf, start_p, end_p)

        try:
            continuity_directive = ""
            if not is_first_chunk and cumulative_anchor:
                continuity_directive = (
                    f"\n=== ACTIVE NOTATIONAL & CONCEPTUAL STATE (DO NOT RE-EXPLAIN) ===\n"
                    f"The following models, parameters, and notation were established in prior slides:\n"
                    f"{cumulative_anchor}\n"
                    f"- ASSUME all notation, variables, and properties listed above are already proven and active. Do NOT re-define them.\n"
                    f"- Advance concepts strictly via DIRECT TECHNICAL DELTAS (stating in 1 direct sentence the exact formal limit or failure of the preceding model this new model resolves). Zero rhetorical or conversational transition padding.\n"
                    f"- Maintain identical analytical, mathematical, and computational caliber (formal hypotheses, structural parameters, test statistics).\n"
                    f"- Preserve full pedagogical depth: anchor newly introduced diagnostics or empirical tests to the statistical mechanisms established in prior chunks, explaining the exact econometric reason for any parameter transformations, circular dilemmas, or distributional shifts.\n"
                    f"- Progressive Narrative Threading (Zero Alienation): Do NOT isolate or detach this chunk from prior material. Weave it seamlessly into the cumulative analytical thread by referencing established outcomes as active, proven premises in a single concise clause, advancing immediately to the new technical delta without duplicating definitions or re-explaining established models.\n"
                )

            checklist_directive = ""
            if topics:
                checklist_lines = "\n".join(f"- Slide {s}: {t}" for s, t in topics)
                checklist_directive = (
                    f"\n=== MANDATORY CHAPTER & TOPIC COVERAGE CHECKLIST ===\n"
                    f"You MUST synthesize EVERY topic listed below in sequential order. Do NOT skip or omit middle sections:\n"
                    f"{checklist_lines}\n"
                )

            chunk_prompt = (
                f"{prompt}\n\n"
                f"=== SLIDE RANGE DIRECTIVE (CHUNK {chunk_label}) ===\n"
                f"This document slice contains slides {start_p} to {end_p} of the complete lecture deck.\n"
                f"- Synthesize ALL topics, code snippets, theoretical mechanisms, and empirical examples from slides {start_p} to {end_p} with maximum academic rigor.\n"
                f"- When inserting visual diagrams (e.g. ![](figure://slide_N)), ALWAYS use the absolute original slide number N (between {start_p} and {end_p}) visible on the slide footer, NEVER the relative page index of this slice.\n"
                f"- Do NOT generate final global closing artifacts (no Conceptual Architecture Mermaid trees, no Active Recall drills, no Boundary Conditions table); these will be synthesized globally across the entire lecture at the end.\n"
                f"- Output ONLY the substantive study sections (## and ###) for slides {start_p} through {end_p} without conversational padding."
                f"{checklist_directive}"
                f"{continuity_directive}"
            )

            chunk_text = self.llm_client.generate_notes(chunk_prompt, chunk_payload)
            notes_part, _ = self._split_notes_and_artifacts(chunk_text)
            notes_clean = notes_part.strip()
        finally:
            reader.cleanup(chunk_payload)

        coverage_ratio, missing_topics = self._evaluate_topic_coverage(topics, notes_clean)
        if depth < 1 and len(topics) >= 3 and coverage_ratio < 0.60 and (end_p - start_p + 1) >= 4:
            print(
                f"    [Quality Gate] Chunk {start_p}-{end_p} copertura insufficiente "
                f"({len(topics) - len(missing_topics)}/{len(topics)} argomenti, {coverage_ratio:.0%}). "
                f"Suddivisione automatica e rigenerazione..."
            )
            mid = (start_p + end_p) // 2
            left_parts = self._run_chunk_with_quality_gate(
                reader=reader,
                document=document,
                source_pdf=source_pdf,
                prompt=prompt,
                start_p=start_p,
                end_p=mid,
                chunk_label=f"{chunk_label}a",
                slide_char_counts=slide_char_counts,
                chunks_dir=chunks_dir,
                cumulative_anchor=cumulative_anchor,
                is_first_chunk=is_first_chunk,
                depth=depth + 1,
            )
            left_anchor = self._extract_chunk_symbolic_anchor("\n\n".join(left_parts)) or cumulative_anchor
            right_parts = self._run_chunk_with_quality_gate(
                reader=reader,
                document=document,
                source_pdf=source_pdf,
                prompt=prompt,
                start_p=mid + 1,
                end_p=end_p,
                chunk_label=f"{chunk_label}b",
                slide_char_counts=slide_char_counts,
                chunks_dir=chunks_dir,
                cumulative_anchor=left_anchor,
                is_first_chunk=False,
                depth=depth + 1,
            )
            return left_parts + right_parts

        return [notes_clean]

    def _process_windowed_slides(
        self,
        document: Document,
        target: NotionTarget,
        prompt: str,
        slide_char_counts: List[int],
        generation_mode: GenerationMode,
    ) -> str:
        """
        Windowed Multi-Call Slide Chunker Character-Driven with Topic Coverage Quality Gate.
        """
        reader = self.readers.get(document.doc_type) or self.readers[DocumentType.SLIDES]
        total_slides = len(slide_char_counts) if slide_char_counts else self._count_slides(document)
        total_chars = sum(slide_char_counts) if slide_char_counts else self._calculate_payload_density(document, None)

        chunk_ranges = self._partition_slides_by_character_budget(
            slide_char_counts=slide_char_counts,
            max_chunk_chars=self.split_threshold_chars,
        )

        print(
            f"    [Adaptive Character Chunker] Rilevati {total_chars} caratteri distribuiti su {total_slides} slide. "
            f"Partizionamento pesato sui caratteri in {len(chunk_ranges)} tranche bilanciate..."
        )

        source_pdf = document.path
        if document.path.suffix.lower() == ".pptx":
            cached_pdf = self._staging_artifact(f"{document.file_hash}_slides.pdf")
            if cached_pdf.exists():
                source_pdf = cached_pdf

        chunk_results: List[str] = []
        chunks_dir = self._staging_subdir("chunks")
        cumulative_anchor = ""

        for chunk_idx, (start_p, end_p) in enumerate(chunk_ranges):
            parts = self._run_chunk_with_quality_gate(
                reader=reader,
                document=document,
                source_pdf=source_pdf,
                prompt=prompt,
                start_p=start_p,
                end_p=end_p,
                chunk_label=f"{chunk_idx + 1}/{len(chunk_ranges)}",
                slide_char_counts=slide_char_counts,
                chunks_dir=chunks_dir,
                cumulative_anchor=cumulative_anchor,
                is_first_chunk=(chunk_idx == 0),
            )
            chunk_results.extend(parts)
            cumulative_anchor = self._extract_chunk_symbolic_anchor("\n\n".join(chunk_results))

        combined_notes = "\n\n---\n\n".join(chunk_results)

        if generation_mode != GenerationMode.NOTES_ONLY:
            print("    [LLM Unified Stage 2] Estrazione schemi concettuali e drills da note aggregate...")
            artifacts_prompt = get_artifacts_extraction_prompt(target.course_name, combined_notes)
            artifacts_text = self.llm_client.generate_notes(artifacts_prompt, combined_notes)
            markdown_text = f"{combined_notes.rstrip()}\n\n{artifacts_text.lstrip()}"
        else:
            markdown_text = combined_notes

        return markdown_text

    def execute(
        self,
        document: Document,
        target: NotionTarget,
        prompt: str,
        generation_mode: GenerationMode = GenerationMode.BOTH,
        force: bool = False,
    ) -> ProcessingResult:
        file_hash = document.file_hash
        entry = self.state_repo.get_entry(file_hash)

        # 1. Idempotency Check
        if entry and entry.status == SyncStatus.SYNCED and not force:
            print("    [Local] File già sincronizzato (Hash invariato) — skip.\n")
            return ProcessingResult(document=document, success=True, page_id=entry.page_id, skipped=True)

        # 2. Self-Healing Rollback
        if entry and entry.status == SyncStatus.SYNCING:
            if entry.page_id:
                try:
                    print(f"    [Rollback] Rilevato caricamento incompleto. Archiviazione pagina orfana ({entry.page_id})...")
                    self.notion_client.archive_page(entry.page_id)
                except Exception as exc:
                    # Remote pages may already be deleted or archived manually; log and clear local lock so re-sync can proceed.
                    print(f"    [Rollback] Warning: impossibile archiviare la pagina orfana ({entry.page_id}): {exc}")
            self.state_repo.remove_entry(file_hash)

        if force and entry and entry.page_id:
            try:
                print(f"    [Force] Archiviazione pagina precedente ({entry.page_id})...")
                self.notion_client.archive_page(entry.page_id)
            except Exception:
                pass
            self.state_repo.remove_entry(file_hash)

        # 3. Extraction & Inference (Staging Cache)
        if self.staging_storage.exists(file_hash):
            print("    [Local] Markdown già presente in staging. Salto inference LLM.")
            markdown_text = self.staging_storage.read(file_hash) or ""
            # Se siamo in GRAPHS_ONLY o BOTH e lo staging non contiene ancora gli artefatti concettuali, li estraiamo on-demand
            notes, artifacts = self._split_notes_and_artifacts(markdown_text)
            if generation_mode in (GenerationMode.GRAPHS_ONLY, GenerationMode.BOTH) and not artifacts:
                print("    [LLM] Staging privo di artefatti concettuali. Estrazione schemi da staging markdown...")
                artifacts_prompt = get_artifacts_extraction_prompt(target.course_name, markdown_text)
                artifacts_text = self.llm_client.generate_notes(artifacts_prompt, markdown_text)
                markdown_text = f"{markdown_text.rstrip()}\n\n{artifacts_text.lstrip()}"
                self.staging_storage.save(file_hash, markdown_text)
        else:
            reader = self.readers.get(document.doc_type) or self.readers[DocumentType.SLIDES]
            slide_char_counts = self._get_slide_character_counts(document)
            total_chars = sum(slide_char_counts) if slide_char_counts else self._calculate_payload_density(document, None)
            total_slides = len(slide_char_counts) if slide_char_counts else self._count_slides(document)

            # ARCHITETTURA: Windowed Slide Chunker Character-Driven.
            # STATISTICA: Il controllo opera prioritariamente sul volume totale di caratteri effettivi (substance-driven).
            # Se la presentazione supera la soglia di caratteri (split_threshold_chars, default: 25.000),
            # si attiva il partizionamento delle slide bilanciato sul volume dei caratteri per prevenire
            # la saturazione dell'output token budget LLM (8.192 token).
            should_chunk_slides = (
                document.doc_type == DocumentType.SLIDES
                and total_slides > 1
                and (
                    total_chars > self.split_threshold_chars
                    or (total_chars == 0 and self.split_threshold_slides and total_slides > self.split_threshold_slides)
                )
            )

            if should_chunk_slides:
                markdown_text = self._process_windowed_slides(
                    document=document,
                    target=target,
                    prompt=prompt,
                    slide_char_counts=slide_char_counts,
                    generation_mode=generation_mode,
                )
                print(f"    [LLM] Assemblati {len(markdown_text)} caratteri totali dai chunk. Salvataggio in staging...")
                self.staging_storage.save(file_hash, markdown_text)
            else:
                payload = reader.read(document)
                try:
                    # ARCHITETTURA: Adaptive Dispatcher (Single-Call vs Two-Stage)
                    # Trade-off: Garantisce 1 sola chiamata per documenti standard (<40k caratteri di sostanza reale),
                    # attivando 2 chiamate solo per documenti massivi per prevenire la saturazione del limite
                    # di output tokens (8k) di Gemini ed evitare la diluizione della qualità analitica.
                    density_chars = self._calculate_payload_density(document, payload)
                    is_heavy = density_chars >= self.split_threshold_chars

                    if is_heavy:
                        print(f"    [Adaptive LLM] Rilevato volume elevato ({density_chars} caratteri >= soglia {self.split_threshold_chars}). Attivazione Two-Stage antifragile...")
                        print("    [LLM Stage 1/2] Sintesi capitolo ad alta risoluzione...")
                        markdown_text = self.llm_client.generate_notes(prompt, payload)

                        # In NOTES_ONLY evitiamo Stage 2 per risparmiare token e latenza
                        if generation_mode != GenerationMode.NOTES_ONLY:
                            print("    [LLM Stage 2/2] Estrazione schemi concettuali e drills da staging markdown...")
                            artifacts_prompt = get_artifacts_extraction_prompt(target.course_name, markdown_text)
                            artifacts_text = self.llm_client.generate_notes(artifacts_prompt, markdown_text)
                            markdown_text = f"{markdown_text.rstrip()}\n\n{artifacts_text.lstrip()}"
                    else:
                        print(f"    [LLM Single-Call] Volume moderato ({density_chars} caratteri < soglia {self.split_threshold_chars}). Generazione note...")
                        markdown_text = self.llm_client.generate_notes(prompt, payload)

                    print(f"    [LLM] Ricevuti {len(markdown_text)} caratteri. Salvataggio in staging...")
                    self.staging_storage.save(file_hash, markdown_text)
                finally:
                    reader.cleanup(payload)

        notes, artifacts = self._split_notes_and_artifacts(markdown_text)

        # 3.1 Esportazione Schemi Concettuali & Mappe Mentali (EdrawMind / OPML)
        # In NOTES_ONLY l'esportazione OPML è disattivata (richieste solo note)
        if self.schema_exporter and generation_mode != GenerationMode.NOTES_ONLY:
            try:
                artifact = self.schema_exporter.extract_artifacts(markdown_text, file_hash, document.stem)
                schema_dir = self._staging_subdir("schemas")
                opml_file = schema_dir / f"{file_hash}.opml"
                opml_file.write_text(artifact.opml_content or "", encoding="utf-8")
                print(f"    [EdrawMind] Mappa OPML esportata in {opml_file}")
            except Exception as e:
                print(f"    [EdrawMind] Warning: esportazione OPML non riuscita: {e}")

        # Risoluzione payload markdown in base alla modalità scelta
        if generation_mode == GenerationMode.NOTES_ONLY:
            target_markdown = notes
        elif generation_mode == GenerationMode.GRAPHS_ONLY:
            if artifacts:
                if not artifacts.startswith("#"):
                    target_markdown = f"# {document.stem}\n\n{artifacts}"
                else:
                    target_markdown = artifacts
            else:
                target_markdown = markdown_text
        else:
            target_markdown = markdown_text

        # Nuova Fase Intermedia: Sostituzione dinamica figure (con path gerarchico)
        target_markdown = self._process_figures(target_markdown, document, target)

        # 4. Notion Loading
        print(f"    [Notion] Creazione pagina ({generation_mode.value})...")
        page_id = self.notion_client.create_page(target.database_id, document.stem)

        # Mark as SYNCING
        self.state_repo.set_entry(SyncEntry(file_hash=file_hash, status=SyncStatus.SYNCING, page_id=page_id))

        # Build and append blocks
        blocks = self.block_builder(target_markdown)
        self.notion_client.append_blocks(page_id, blocks)

        # Mark as SYNCED
        self.state_repo.set_entry(SyncEntry(file_hash=file_hash, status=SyncStatus.SYNCED, page_id=page_id))
        print(f"    [Notion] OK — {len(blocks)} blocchi archiviati ({generation_mode.value}).\n")

        return ProcessingResult(document=document, success=True, page_id=page_id, skipped=False)

