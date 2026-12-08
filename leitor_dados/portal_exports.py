"""Bounded XLSX and printable PDF exports for grouped portal search results.

Exports contain snapshots of the stored source fields, not current assertions
about people. Identifiers and source flags remain text, including leading zeros.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import threading
from xml.sax.saxutils import escape


MAX_XLSX_PEOPLE = 10000
MAX_PDF_PEOPLE = 500
MAX_XLSX_FACTS = 250000
MAX_FACTS_PER_PERSON = 100
MAX_PDF_FACTS_PER_KIND = 10
MAX_XLSX_BYTES = 64 * 1024**2
MAX_PDF_BYTES = 32 * 1024**2
EXCEL_TEXT_UNITS = 32767
_FILTERS = {
    "q": "Busca", "documento": "Documento", "nome": "Nome", "telefone": "Telefone",
    "cep": "CEP", "uf": "UF", "cidade": "Cidade", "bairro": "Bairro", "endereco": "Endereço",
    "limit": "Limite solicitado", "truncated": "Resultado limitado",
}
_PHONE = ("ddd", "telefone", "whatsapp", "tipo_pessoa", "fone_nota", "classificacao",
          "dtatualizacao", "bloqueio", "blacklist", "cpfvalido")
_ADDRESS = ("cep", "uf", "cidade", "bairro", "endereco", "latitude", "longitude",
            "dtatualizacao", "tipo_pessoa")
_AUX = ("valor", "municipio", "uf", "nome", "campo01", "campo02", "campo05", "campo07",
        "campo09", "campo10", "campo11", "campo12", "campo13", "campo14", "campo15")
_HEADERS = {
    "ddd": "DDD", "telefone": "Telefone", "whatsapp": "WhatsApp (flag da fonte)",
    "tipo_pessoa": "Tipo de pessoa", "fone_nota": "Nota da fonte", "classificacao": "Classificação",
    "dtatualizacao": "Atualização na fonte", "bloqueio": "Bloqueio (flag)", "blacklist": "Blacklist (flag)",
    "cpfvalido": "CPF válido (flag)", "cep": "CEP", "uf": "UF", "cidade": "Cidade", "bairro": "Bairro",
    "endereco": "Endereço", "latitude": "Latitude", "longitude": "Longitude", "valor": "Valor na fonte",
    "municipio": "Município", "nome": "Nome na fonte",
}
_FONT_LOCK = threading.Lock()
_FONT_NAMES = None
_FONT_GLYPHS = None


class PortalExportError(ValueError):
    """Controlled user-facing export failure without record contents."""


class _BoundedBuffer(BytesIO):
    def __init__(self, maximum):
        super().__init__()
        self.maximum = maximum

    def write(self, data):
        if self.tell() + len(data) > self.maximum:
            raise PortalExportError("A exportação excedeu o limite de tamanho; reduza a quantidade de pessoas.")
        return super().write(data)


def _text(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(value)


def _valid_xml_char(char):
    point = ord(char)
    return point in (9, 10, 13) or 0x20 <= point <= 0xD7FF or 0xE000 <= point <= 0xFFFD or 0x10000 <= point <= 0x10FFFF


def _xml_text(value):
    # XML 1.0 cannot store control bytes. Keep their codepoints visible instead
    # of discarding them or allowing an invalid workbook/PDF paragraph.
    return "".join(char if _valid_xml_char(char) else f"\\u{ord(char):04X}" for char in _text(value))


def _chunks(text, units=EXCEL_TEXT_UNITS):
    result, start, used = [], 0, 0
    for index, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > units:
            result.append(text[start:index])
            start, used = index, 0
        used += width
    result.append(text[start:])
    return result


def _people(people, maximum):
    if isinstance(people, (str, bytes, Mapping)) or not isinstance(people, Iterable):
        raise PortalExportError("A exportação exige uma lista de pessoas.")
    result, facts = [], 0
    for person in people:
        if len(result) >= maximum:
            raise PortalExportError(f"Esta exportação aceita até {maximum} pessoas; refine os filtros.")
        if not isinstance(person, Mapping) or not isinstance(person.get("documento"), str):
            raise PortalExportError("Pessoa sem documento textual na exportação.")
        for role in ("telefones", "enderecos", "auxilios"):
            values = person.get(role, [])
            if not isinstance(values, (list, tuple)) or any(not isinstance(value, Mapping) for value in values):
                raise PortalExportError("Estrutura de registros inválida para exportação.")
            if len(values) > MAX_FACTS_PER_PERSON:
                raise PortalExportError("Há registros demais por pessoa; solicite os detalhes em lotes menores.")
            facts += len(values)
        if facts > MAX_XLSX_FACTS:
            raise PortalExportError("Há registros demais nesta exportação; reduza a quantidade de pessoas.")
        result.append(person)
    return result


def _when():
    return datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M:%S UTC")


def _filter_rows(filters):
    if filters is None:
        return []
    if not isinstance(filters, Mapping):
        raise PortalExportError("Filtros de exportação inválidos.")
    return [(label, _text(filters[key])) for key, label in _FILTERS.items()
            if key in filters and filters[key] not in (None, "")]


def _count(person, role):
    counts = person.get("counts")
    value = counts.get(role) if isinstance(counts, Mapping) else None
    return value if type(value) is int and value >= 0 else len(person.get(role, []))


def _limited(person):
    return bool(person.get("truncated")) or any(_count(person, role) > len(person.get(role, []))
                                                for role in ("telefones", "enderecos", "auxilios"))


def export_xlsx(people, filters=None):
    """Return a real XLSX with text identifiers, source details and safe cells.

    Data beyond Excel's text-cell limit is moved, without loss, to numbered
    continuation rows in TextosLongos. The original cell contains its reference.
    """
    try:
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        raise PortalExportError("Exportação Excel indisponível; instale as dependências do portal.") from None

    people = _people(people, MAX_XLSX_PEOPLE)
    filters = _filter_rows(filters)
    workbook = Workbook(write_only=True)
    workbook.properties.creator = "Leitor de Dados"
    workbook.properties.title = "Consulta de pessoas"
    workbook.properties.description = "Recorte dos registros encontrados pelos filtros informados."
    long_text = []
    fonts = {"title": Font(name="Helvetica Neue", size=14, bold=True, color="1D1D1F"),
             "header": Font(name="Helvetica Neue", size=10, bold=True, color="1D1D1F"),
             "body": Font(name="Helvetica Neue", size=10, color="1D1D1F")}

    def cell(sheet, value, *, style="body", reference=None):
        numeric = type(value) in (int, float)
        original = value
        value = _xml_text(value)
        parts = _chunks(value)
        if len(parts) > 1 and reference is not None:
            key = f"T{len(long_text) + 1:06d}"
            long_text.append((key, reference, parts))
            value = f"[Texto completo em TextosLongos: {key}]"
        elif len(parts) > 1:
            raise PortalExportError("Um texto de controle excedeu o limite do Excel.")
        result = WriteOnlyCell(sheet, value=original if numeric else value)
        result.data_type = "n" if numeric else "s"  # '=...' is literal text.
        result.number_format = "#,##0" if numeric else "@"
        result.font = fonts[style]
        result.alignment = Alignment(vertical="center", wrap_text=True)
        if style == "header":
            result.fill = PatternFill("solid", fgColor="F2F2F4")
        return result

    def sheet(name, title, headers, widths):
        current = workbook.create_sheet(name)
        current.sheet_view.showGridLines = False
        current.column_dimensions["A"].width = 2
        from openpyxl.utils import get_column_letter
        for index, width in enumerate(widths, 2):
            current.column_dimensions[get_column_letter(index)].width = width
        current.freeze_panes = "D6"
        current.sheet_properties.pageSetUpPr.fitToPage = True
        current.page_setup.orientation = "landscape"
        current.page_setup.paperSize = "9"  # OOXML A4, also on write-only worksheets.
        current.page_setup.fitToWidth = 1
        current.page_setup.fitToHeight = 0
        current.print_title_rows = "1:5"
        current.row_dimensions[2].height = 23
        current.row_dimensions[5].height = 28
        current.append([])
        current.append([None, cell(current, title, style="title")])
        current.append([None, cell(current, name)])
        current.append([])
        current.append([None, *(cell(current, value, style="header") for value in headers)])
        return current

    sheets = {}
    summary = sheet("Resumo", "Consulta de pessoas", ("Informação", "Valor"), (29, 98))
    summary_rows = [("Exportado em", _when()), ("Pessoas exportadas", len(people)),
                    ("Pessoas com detalhes limitados", sum(_limited(person) for person in people)),
                    ("Origem", "Informações armazenadas na base; não comprovam situação cadastral atual."),
                    ("Identificadores e flags", "Preservados como texto. A flag WhatsApp é o valor registrado na fonte."),
                    ("Campos de controle XML", "Caracteres incompatíveis com XML são representados pelo código \\uXXXX."),
                    *filters]
    for number, values in enumerate(summary_rows, 6):
        summary.append([None, *(cell(summary, value, reference=f"Resumo!{number}:{index}")
                                for index, value in enumerate(values, 2))])

    sheets["Pessoas"] = sheet("Pessoas", "Pessoas encontradas",
                              ("Documento", "Nome", "Telefones na base", "Endereços na base", "Auxílios na base", "Detalhes limitados"),
                              (22, 42, 20, 20, 20, 22))
    row_numbers = {"Pessoas": 5}
    detail_specs = (("telefones", "Telefones", _PHONE), ("enderecos", "Enderecos", _ADDRESS), ("auxilios", "Auxilios", _AUX))
    for role, name, fields in detail_specs:
        headers = ("Documento", "Nome", *(_HEADERS.get(field, field) for field in fields), "Outros campos da fonte (JSON)")
        widths = (22, 40, *(45 if field in {"endereco", "nome"} else 25 for field in fields), 65)
        sheets[name] = sheet(name, name, headers, widths)
        row_numbers[name] = 5

    def append(name, values):
        row_numbers[name] += 1
        if row_numbers[name] > 1048576:
            raise PortalExportError("O resultado excedeu o limite de linhas do Excel; refine os filtros.")
        current = sheets[name]
        current.append([None, *(cell(current, value, reference=f"{name}!{row_numbers[name]}:{index}")
                                for index, value in enumerate(values, 2))])

    for person in people:
        document, name = person["documento"], person.get("nome")
        append("Pessoas", (document, name, *(_count(person, role) for role in ("telefones", "enderecos", "auxilios")),
                            "Sim" if _limited(person) else "Não"))
        for role, sheet_name, fields in detail_specs:
            for fact in person.get(role, []):
                extra = {key: value for key, value in fact.items() if key not in fields}
                append(sheet_name, (document, name, *(fact.get(field) for field in fields), _text(extra) if extra else ""))
    for name, current in sheets.items():
        from openpyxl.utils import get_column_letter
        last_column = 7 if name == "Pessoas" else len(next(fields for _, label, fields in detail_specs if label == name)) + 4
        current.auto_filter.ref = f"B5:{get_column_letter(last_column)}{max(5, row_numbers[name])}"
    if long_text:
        current = sheet("TextosLongos", "Textos completos em partes", ("Referência", "Célula de origem", "Parte", "Total de partes", "Texto"),
                        (22, 34, 16, 18, 120))
        for key, reference, parts in long_text:
            for index, part in enumerate(parts, 1):
                current.append([None, *(cell(current, value) for value in (key, reference, index, len(parts), part))])
    output = _BoundedBuffer(MAX_XLSX_BYTES)
    try:
        workbook.save(output)
        return output.getvalue()
    except PortalExportError:
        raise
    except (ValueError, TypeError, OverflowError):
        raise PortalExportError("Não foi possível gerar a planilha com estes registros.") from None
    finally:
        output.close()


def _pdf_fonts():
    global _FONT_NAMES, _FONT_GLYPHS
    with _FONT_LOCK:
        if _FONT_NAMES is not None:
            return _FONT_NAMES
        import reportlab
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        bundled = Path(reportlab.__file__).parent / "fonts"
        candidates = ((Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
                      (bundled / "Vera.ttf", bundled / "VeraBd.ttf"))
        for normal, bold in candidates:
            if normal.is_file() and bold.is_file():
                pdfmetrics.registerFont(TTFont("PortalSans", str(normal)))
                pdfmetrics.registerFont(TTFont("PortalSansBold", str(bold)))
                pdfmetrics.registerFontFamily("PortalSans", normal="PortalSans", bold="PortalSansBold",
                                              italic="PortalSans", boldItalic="PortalSansBold")
                _FONT_NAMES = ("PortalSans", "PortalSansBold")
                _FONT_GLYPHS = pdfmetrics.getFont("PortalSans").face.charToGlyph
                return _FONT_NAMES
        _FONT_NAMES, _FONT_GLYPHS = ("Helvetica", "Helvetica-Bold"), None
        return _FONT_NAMES


def export_pdf(people, filters=None):
    """Return a paginated, compact A4 report with explicitly bounded details."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, HRFlowable, KeepTogether
    except ImportError:
        raise PortalExportError("Exportação PDF indisponível; instale as dependências do portal.") from None
    people = _people(people, MAX_PDF_PEOPLE)
    filters = _filter_rows(filters)
    normal, bold = _pdf_fonts()
    palette = {"ink": colors.HexColor("#1D1D1F"), "muted": colors.HexColor("#626269"),
               "blue": colors.HexColor("#0066CC"), "line": colors.HexColor("#DCDCE1")}
    styles = {
        "title": ParagraphStyle("PortalTitle", fontName=bold, fontSize=27, leading=33, textColor=palette["ink"], spaceAfter=9),
        "subtitle": ParagraphStyle("PortalSubtitle", fontName=normal, fontSize=9, leading=14, textColor=palette["muted"], spaceAfter=8),
        "name": ParagraphStyle("PortalName", fontName=bold, fontSize=14, leading=19, textColor=palette["ink"], spaceBefore=13,
                               spaceAfter=3, keepWithNext=True, splitLongWords=True),
        "document": ParagraphStyle("PortalDocument", fontName=normal, fontSize=9, leading=13, textColor=palette["blue"], spaceAfter=7,
                                   keepWithNext=True, splitLongWords=True),
        "section": ParagraphStyle("PortalSection", fontName=bold, fontSize=9, leading=13, textColor=palette["ink"], spaceBefore=6,
                                  spaceAfter=3, keepWithNext=True),
        "body": ParagraphStyle("PortalBody", fontName=normal, fontSize=9, leading=14, alignment=TA_LEFT, textColor=palette["ink"],
                               spaceAfter=4, splitLongWords=True, allowWidows=0, allowOrphans=0),
        "note": ParagraphStyle("PortalNote", fontName=normal, fontSize=8, leading=12, textColor=palette["muted"], spaceAfter=5,
                               splitLongWords=True),
    }
    story = []
    unsupported = False
    shortened = False

    def text(value, maximum=700):
        nonlocal unsupported, shortened
        result = _xml_text(value)
        if len(result) > maximum:
            result = result[:maximum] + " [texto resumido; consulte o Excel]"
            shortened = True
        output = []
        for char in result:
            point = ord(char)
            # Some TrueType faces include non-BMP glyphs while the PDF
            # ToUnicode mapping generated by ReportLab cannot round-trip them.
            # Keep an explicit, searchable codepoint rather than a broken glyph.
            supported = point <= 0xFFFF and (point in (9, 10, 13) or (
                point in _FONT_GLYPHS if _FONT_GLYPHS is not None else point <= 255))
            if supported:
                output.append(char)
            else:
                output.append(f"[U+{point:04X}]")
                unsupported = True
        return escape("".join(output)).replace("\n", "<br/>")

    def paragraph(value, style="body"):
        story.append(Paragraph(value, styles[style]))

    when = _when()
    paragraph("Consulta de pessoas", "title")
    paragraph(f"{len(people):,} pessoas exportadas · {text(when)}".replace(",", "."), "subtitle")
    if filters:
        paragraph("Filtros aplicados", "section")
        for label, value in filters:
            paragraph(f"<b>{text(label)}</b>: {text(value)}", "note")
    paragraph("Recorte das informações armazenadas nas fontes. Datas, valores e flags refletem esses registros e não comprovam a situação atual.", "note")
    paragraph("O PDF apresenta até 10 registros de cada origem por pessoa. Use o Excel para mais detalhes do recorte exportado.", "note")
    story.append(Spacer(1, 5 * mm))
    if not people:
        paragraph("Nenhuma pessoa encontrada para os filtros informados.")
    for person in people:
        first_flowable = len(story)
        story.append(HRFlowable(width="100%", thickness=0.5, color=palette["line"], spaceBefore=6))
        paragraph(text(person.get("nome") or "Nome não disponível", 300), "name")
        paragraph(f"Documento: {text(person['documento'], 150)}", "document")
        for role, label in (("telefones", "Telefones"), ("enderecos", "Endereços"), ("auxilios", "Auxílios")):
            facts = person.get(role, [])
            count = _count(person, role)
            paragraph(f"{label} <font color='#626269'>({count})</font>", "section")
            if not facts:
                paragraph("Sem registro disponível neste recorte.", "note")
            for fact in facts[:MAX_PDF_FACTS_PER_KIND]:
                if role == "telefones":
                    line = f"({text(fact.get('ddd'))}) {text(fact.get('telefone'))}"
                    if fact.get("whatsapp") not in (None, ""):
                        line += f" · WhatsApp (flag da fonte): {text(fact['whatsapp'])}"
                    if fact.get("dtatualizacao"):
                        line += f" · Atualização: {text(fact['dtatualizacao'])}"
                elif role == "enderecos":
                    components = [text(fact.get(key)) for key in ("endereco", "bairro", "cidade", "uf") if fact.get(key)]
                    line = " · ".join(components) or "Endereço não informado"
                    if fact.get("cep"):
                        line += f" · CEP {text(fact['cep'])}"
                    if fact.get("dtatualizacao"):
                        line += f" · Atualização: {text(fact['dtatualizacao'])}"
                    if fact.get("latitude") or fact.get("longitude"):
                        line += f" · Coordenadas: {text(fact.get('latitude'))}, {text(fact.get('longitude'))}"
                else:
                    line = f"Valor na fonte: {text(fact.get('valor')) or 'não informado'}"
                    if fact.get("municipio") or fact.get("uf"):
                        line += " · " + " / ".join(text(fact[key]) for key in ("municipio", "uf") if fact.get(key))
                    if fact.get("campo05"):
                        line += f" · Referência na fonte: {text(fact['campo05'])}"
                paragraph(line)
            shown = min(len(facts), MAX_PDF_FACTS_PER_KIND)
            if count > shown:
                paragraph(f"Exibidos {shown} de {count} registros. Os detalhes deste PDF estão limitados.", "note")
        if _limited(person):
            paragraph("A consulta de origem limitou os detalhes desta pessoa. Refine o filtro para consultar os demais registros.", "note")
        # A short person's block stays together; an oversized block can still
        # split naturally across pages instead of raising a layout error.
        story[first_flowable:] = [KeepTogether(story[first_flowable:])]
    if shortened:
        paragraph("Alguns textos longos foram resumidos para caber no relatório. O Excel conserva os textos recebidos na exportação.", "note")
    if unsupported:
        paragraph("Caracteres não disponíveis na fonte do PDF são identificados pelo código U+XXXX. O Excel conserva os caracteres originais.", "note")

    output = _BoundedBuffer(MAX_PDF_BYTES)
    document = SimpleDocTemplate(output, pagesize=A4, rightMargin=18 * mm, leftMargin=18 * mm,
                                topMargin=21 * mm, bottomMargin=20 * mm, title="Consulta de pessoas", author="Leitor de Dados",
                                pageCompression=1)

    def page(canvas, doc):
        canvas.saveState()
        width, height = A4
        canvas.setStrokeColor(palette["line"])
        canvas.setLineWidth(0.5)
        canvas.line(18 * mm, height - 14 * mm, width - 18 * mm, height - 14 * mm)
        canvas.setFont(bold, 8)
        canvas.setFillColor(palette["ink"])
        canvas.drawString(18 * mm, height - 11 * mm, "LEITOR DE DADOS")
        canvas.setFont(normal, 8)
        canvas.setFillColor(palette["muted"])
        canvas.drawRightString(width - 18 * mm, 12 * mm, f"Página {doc.page}")
        canvas.drawString(18 * mm, 12 * mm, "Consulta de pessoas | Recorte da base")
        canvas.restoreState()

    try:
        document.build(story, onFirstPage=page, onLaterPages=page)
        return output.getvalue()
    except PortalExportError:
        raise
    except (ValueError, TypeError, OverflowError):
        raise PortalExportError("Não foi possível formatar o PDF com estes registros.") from None
    finally:
        output.close()
