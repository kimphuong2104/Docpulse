import hashlib
from dataclasses import dataclass
from pathlib import Path

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
from docling.document_converter import (
    DocumentConverter,
    MarkdownFormatOption,
    PdfFormatOption,
    PowerpointFormatOption,
    WordFormatOption,
)


@dataclass
class ParsedDocument:
    filename: str
    file_hash: str
    markdown: str
    num_pages: int | None = None


class DoclingDocumentParser:
    """Khởi tạo một lần để tái sử dụng model trong suốt vòng đời ứng dụng/worker."""

    def __init__(self, enable_ocr: bool = True, high_accuracy_tables: bool = True) -> None:
        pipeline_options = PdfPipelineOptions()
        pipeline_options.do_ocr = enable_ocr
        pipeline_options.do_table_structure = True
        pipeline_options.table_structure_options.do_cell_matching = True
        pipeline_options.table_structure_options.mode = (
            TableFormerMode.ACCURATE if high_accuracy_tables else TableFormerMode.FAST
        )

        self.converter = DocumentConverter(
            allowed_formats=[InputFormat.PDF, InputFormat.DOCX, InputFormat.PPTX, InputFormat.MD],
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
                InputFormat.DOCX: WordFormatOption(),
                InputFormat.PPTX: PowerpointFormatOption(),
                InputFormat.MD: MarkdownFormatOption(),
            },
        )

    @staticmethod
    def compute_sha256(file_path: Path) -> str:
        hasher = hashlib.sha256()
        with file_path.open("rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                hasher.update(chunk)
        return hasher.hexdigest()

    def sections(self, file_path: Path) -> list[tuple[int | None, str]]:
        result = self.converter.convert(str(file_path))
        document = result.document
        pages = getattr(document, "pages", {}) or {}
        numbers: list[int] = []
        for key in pages:
            try:
                numbers.append(int(key))
            except (TypeError, ValueError):
                continue
        numbers = sorted(set(numbers))
        found: list[tuple[int | None, str]] = []
        for number in numbers[:40]:
            text = document.export_to_markdown(page_no=number).strip()
            if text:
                found.append((number, text[:8000]))
        if found:
            return found
        whole = document.export_to_markdown().strip()
        if whole:
            return [(None, whole[:20000])]
        return []

    def parse(self, file_path_str: str) -> ParsedDocument:
        file_path = Path(file_path_str)
        if not file_path.exists() or not file_path.is_file():
            raise FileNotFoundError(f"Không tìm thấy file: {file_path}")

        file_hash = self.compute_sha256(file_path)
        parts = self.sections(file_path)
        if not parts:
            raise ValueError(f"Không đọc được chữ trong file: {file_path.name}")
        markdown_text = "\n\n".join(text for _, text in parts)
        page_numbers = [number for number, _ in parts if number]
        return ParsedDocument(
            filename=file_path.name,
            file_hash=file_hash,
            markdown=markdown_text,
            num_pages=max(page_numbers) if page_numbers else None,
        )