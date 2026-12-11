"""Export the complete filtered result, reading bounded pages into a disk file."""
from __future__ import annotations

import json
from tempfile import TemporaryFile
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from .acervo_visibility import hidden_text_reason
from .portal_exports import _pdf_fonts, _xml_text
from .portal_search import validate_filters


HEADERS = ('Base', 'Nome', 'Documento / Registro', 'Telefone', 'Localização', 'Contexto', 'Tipo', 'Origem')
EXCEL_ROWS = 1048575  # One additional row is reserved for the header.
MAX_RECORDS = 2**53 - 1
PRIORITY = ('q', 'documento', 'telefone', 'nome', 'cep', 'endereco', 'bairro', 'cidade', 'uf')


def capability(enabled):
    return {'enabled': bool(enabled), 'formats': {
        kind: {'max_records': MAX_RECORDS, 'allow_all': True} for kind in ('xlsx', 'pdf')
    }}


def archive_query(filters):
    return next((str(filters.get(key, '')).strip() for key in PRIORITY
                 if 3 <= len(str(filters.get(key, '')).strip()) <= 256), '')


def _person_row(person):
    phones, addresses = person.get('telefones') or [], person.get('enderecos') or []
    phone, address = (phones[0] if phones else {}), (addresses[0] if addresses else {})
    number, ddd = str(phone.get('telefone') or ''), str(phone.get('ddd') or '')
    if number.isdigit() and len(number) in (8, 9):
        number = number[:-4] + '-' + number[-4:]
    locality = ' · '.join(filter(None, (address.get('bairro'), ' / '.join(filter(None,
                          (address.get('cidade'), address.get('uf')))))))
    document = str(person.get('documento') or 'Documento não informado')
    if document.isdigit() and len(document) == 11:
        document = f'{document[:3]}.{document[3:6]}.{document[6:9]}-{document[9:]}'
    elif document.isdigit() and len(document) == 14:
        document = f'{document[:2]}.{document[2:5]}.{document[5:8]}/{document[8:12]}-{document[12:]}'
    counts = person.get('counts') or {}
    context = [locality] if locality else []
    for key, label, items in (('telefones', 'telefone(s)', phones), ('enderecos', 'endereço(s)', addresses)):
        count = counts.get(key, len(items))
        if isinstance(count, int) and count > 1:
            context.append(f'+{count - 1} {label} disponível(is)')
    return ('Pessoas', person.get('nome') or 'Nome não informado', document,
            ' '.join(filter(None, (f'({ddd})' if ddd else '', number))) or 'Não informado',
            address.get('endereco') or 'Não informada', ' · '.join(context), '', '')


def _archive_row(record):
    preview = record.get('data_preview')
    if hidden_text_reason(preview, record.get('binary_bytes', 0), text_truncated=record.get('text_truncated', False)):
        return None
    try:
        data = json.loads(preview) if isinstance(preview, str) else preview
    except (ValueError, TypeError):
        data = None
    name = 'Nome não informado'
    if isinstance(data, dict):
        text = data.get('texto') if isinstance(data.get('texto'), str) else ''
        candidates = [*(text.split('|')[1:2]), *(text.split(',')[1:2]),
                      *(data.get(key) for key in ('NOME DO PROFISSIONAL', 'NOME COMPLETO', 'NOME', 'Nome', 'nome', 'nome_completo'))]
        name = next((value.strip() for value in candidates if isinstance(value, str) and value.strip()), name)
    source = record.get('source') or {}
    return ('Acervo', name, f"Registro {record['id']}", '', '',
            f"Fonte {record.get('source_id', source.get('id', '—'))}",
            record.get('type') or 'Registro', str(source.get('path') or record.get('table') or 'Fonte do acervo')[:160])


def iter_rows(people, acervo, filters, query, limit, summary):
    """Always start both searches at the beginning, independent of the UI page."""
    emitted = 0
    if people is not None:
        cursor = None
        while limit is None or emitted < limit:
            budget = min(100, limit - emitted) if limit is not None else 100
            result = people.search(filters, limit=budget, cursor=cursor)
            batch = result.get('people')
            if not isinstance(batch, list) or len(batch) > budget:
                raise ValueError('Invalid people export page')
            for person in batch:
                yield _person_row(person)
                emitted += 1
                summary['pessoas'] += 1
            if not result.get('has_more'):
                break
            following = result.get('next_cursor')
            if not batch or not isinstance(following, str) or not following or following == cursor:
                raise ValueError('Invalid people export cursor')
            cursor = following
    if acervo is not None and query:
        after, upper = 0, None
        while limit is None or emitted < limit:
            budget = min(50, limit - emitted) if limit is not None else 50
            result = acervo.global_search(q=query, after_id=after, limit=budget)
            batch = result.get('records')
            if not isinstance(batch, list) or len(batch) > budget:
                raise ValueError('Invalid archive export page')
            index = result.get('index') or {}
            if (result.get('skipped_ranges') or index.get('state') in {'building', 'partial'}
                    or index.get('gap_count', 0)):
                summary['coverage_partial'] = True
            current_upper = result.get('upper_id')
            if upper is not None and current_upper != upper:
                raise ValueError('Archive coverage changed during export')
            upper = current_upper
            for record in batch:
                row = _archive_row(record)
                if row is not None:
                    yield row
                    emitted += 1
                    summary['acervo'] += 1
            if not result.get('has_more'):
                break
            following = result.get('next_after_id')
            if type(following) is not int or following <= after:
                raise ValueError('Invalid archive export cursor')
            after = following
    summary['registros'] = emitted


def _sheet_row(values, number):
    cells = []
    for column, value in enumerate(values):
        text = _xml_text(value)
        if len(text.encode('utf-16-le')) // 2 > 32767:
            raise ValueError('Excel cell exceeds its text capacity')
        cells.append(f'<c r="{chr(65 + column)}{number}" s="{1 if number == 1 else 2}" t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>')
    return ('<row r="' + str(number) + '">' + ''.join(cells) + '</row>').encode('utf-8')


def _xlsx(output, rows, filters, summary):
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    sheets = []
    with ZipFile(output, 'w', compression=ZIP_DEFLATED, compresslevel=1, allowZip64=True) as package:
        stream = None
        try:
            for row in rows:
                if stream is None or number > EXCEL_ROWS:
                    if stream is not None:
                        stream.write(b'</sheetData></worksheet>')
                        stream.close()
                    sheets.append(f'Resultados {len(sheets) + 1}')
                    stream = package.open(f'xl/worksheets/sheet{len(sheets)}.xml', 'w', force_zip64=True)
                    columns = ''.join(f'<col min="{i}" max="{i}" width="{width}" customWidth="1"/>'
                                      for i, width in enumerate((13, 34, 24, 21, 42, 42, 20, 48), 1))
                    stream.write((f'<worksheet xmlns="{ns}"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" state="frozen"/></sheetView></sheetViews><cols>{columns}</cols><sheetData>').encode())
                    stream.write(_sheet_row(HEADERS, 1))
                    number = 1
                number += 1
                stream.write(_sheet_row(row, number))
        finally:
            if stream is not None:
                stream.write(b'</sheetData></worksheet>')
                stream.close()
        sheets.append('Resumo')
        notes = [('Exportação', 'Resultados do filtro desde o início, incluindo todas as páginas'),
                 ('Registros', summary['registros']), ('Pessoas', summary['pessoas']), ('Acervo', summary['acervo']),
                 ('Cobertura', 'Parcial: há trechos não disponíveis no índice' if summary['coverage_partial'] else 'Resultados disponíveis das consultas'),
                 *((key, value) for key, value in filters.items() if value)]
        package.writestr(f'xl/worksheets/sheet{len(sheets)}.xml',
                         f'<worksheet xmlns="{ns}"><sheetData>'.encode() +
                         b''.join(_sheet_row(row, i + 1) for i, row in enumerate(notes)) + b'</sheetData></worksheet>')
        package.writestr('xl/workbook.xml', f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets>' +
                         ''.join(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>' for i, name in enumerate(sheets, 1)) + '</sheets></workbook>')
        package.writestr('xl/_rels/workbook.xml.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
                         ''.join(f'<Relationship Id="rId{i}" Type="{rel}/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(sheets) + 1)) +
                         f'<Relationship Id="rId{len(sheets) + 1}" Type="{rel}/styles" Target="styles.xml"/></Relationships>')
        package.writestr('xl/styles.xml', f'<styleSheet xmlns="{ns}"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF243B53"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
        package.writestr('_rels/.rels', f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        package.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
                         ''.join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1, len(sheets) + 1)) +
                         '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>')


def _pdf(output, rows, filters, summary):
    import textwrap
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib.utils import simpleSplit

    normal, bold = _pdf_fonts()
    canvas = Canvas(output, pagesize=A4, pageCompression=1)
    page, y = 0, 0

    def start():
        nonlocal page, y
        page += 1
        canvas.setFont(bold, 16)
        canvas.drawString(36, 800, 'Resultados da pesquisa')
        canvas.setFont(normal, 8)
        canvas.drawString(36, 783, 'Todas as páginas do filtro · Pessoas e acervo')
        canvas.drawString(36, 22, f'Página {page}')
        y = 760

    def line(value, strong=False):
        nonlocal y
        font = bold if strong else normal
        for part in str(value).splitlines() or ['']:
            for piece in textwrap.wrap(part, 90, break_long_words=True) or ['']:
                for wrapped in simpleSplit(piece, font, 9, 520):
                    if y < 44:
                        canvas.showPage()
                        start()
                    canvas.setFont(font, 9)
                    canvas.drawString(36, y, wrapped)
                    y -= 13

    start()
    for number, row in enumerate(rows, 1):
        line(f'{number}. {row[0]} · {row[1]}', True)
        for heading, value in zip(HEADERS[2:], row[2:]):
            if value:
                line(f'{heading}: {value}')
        y -= 8
    line(f"Total exportado: {summary['registros']}", True)
    for key, value in filters.items():
        if value:
            line(f'Filtro {key}: {value}')
    if summary['coverage_partial']:
        line('Cobertura parcial: há trechos não disponíveis no índice.')
    canvas.save()


def build_export(people, acervo, filters, *, format, archive_text='', limit=None):
    validate_filters(filters)
    query = archive_query(filters)
    if archive_text and archive_text != query:
        raise ValueError('Archive query does not match the current filters')
    if people is None and (acervo is None or not query):
        raise ValueError('No configured search supports these filters')
    summary = {'pessoas': 0, 'acervo': 0, 'registros': 0, 'coverage_partial': False}
    output = TemporaryFile('w+b')
    try:
        rows = iter_rows(people, acervo, filters, query, limit, summary)
        (_xlsx if format == 'xlsx' else _pdf)(output, rows, filters, summary)
        output.seek(0)
        return output, summary
    except BaseException:
        output.close()
        raise


def file_chunks(file):
    try:
        while chunk := file.read(256 * 1024):
            yield chunk
    finally:
        file.close()
