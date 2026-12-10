"""Copy an archive without hidden rows, preserving the original for recovery."""
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from time import monotonic

from .acervo_browser import AcervoBrowser, MAX_ID, STATES
from .acervo_diagnostics import _identity, _real
from .acervo_import import APPLICATION_ID, _open_database
from .acervo_index_build import _separate_namespaces, _sidecars, _writer_lock
from .acervo_visibility import CLEANUP_POLICY, hidden_record_reason


class AcervoCleanError(ValueError):
    pass


_COUNTERS = ("source_rows", "processed_rows", "kept_rows", "removed_rows", "empty_rows",
             "title_rows", "separator_rows", "single_binary_rows", "unreadable_rows",
             "gap_count", "removed_sources")
_REASONS = {"empty": "empty_rows", "title": "title_rows", "separator": "separator_rows",
            "single_binary": "single_binary_rows"}
_SOURCE_COLUMNS = "id,caminho,destino,assinatura,formato,estado,linhas,checkpoint,erro"


def _emit(progress, stage, **values):
    if progress:
        progress({"stage": stage, **values})


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _positive(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise AcervoCleanError("Confira os limites de cache e lote da limpeza.")


def _manifest(path, source, identity, destination, *, create=False):
    """The OS lease also identifies our resumable destination before recovery."""
    expected = {"policy": CLEANUP_POLICY, "source": str(source),
                "identity": list(identity), "output": str(destination)}
    if create:
        with path.open("rb") as stream:
            stream.seek(1)
            existing = stream.read(32768)
        if existing:
            try:
                previous = json.loads(existing.decode("utf-8"))
            except (ValueError, UnicodeError, RecursionError):
                raise AcervoCleanError("A reserva existente pertence a outro trabalho; nada foi substituido.") from None
            if not isinstance(previous, dict) or any(previous.get(k) != v for k, v in expected.items()):
                raise AcervoCleanError("A reserva existente pertence a outra origem.")
        values = dict(expected, output_identity=list(_identity(destination)[:2]))
        with path.open("r+b") as stream:
            stream.seek(1)  # Byte zero belongs to the reusable writer lease.
            stream.write(_json(values).encode("utf-8"))
            stream.truncate()
            stream.flush()
            os.fsync(stream.fileno())
        return
    if path.stat().st_size > 32768:
        raise AcervoCleanError("A reserva de limpeza possui formato desconhecido.")
    try:
        with path.open("rb") as stream:
            stream.seek(1)
            raw = stream.read(32768)
        values = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        raise AcervoCleanError("O destino existente nao possui reserva de limpeza valida.") from None
    if (not isinstance(values, dict) or any(values.get(k) != v for k, v in expected.items())
            or values.get("output_identity") != list(_identity(destination)[:2])):
        raise AcervoCleanError("A origem ou o destino mudou; preserve a copia e escolha outro arquivo.")


def _lease_marker(path, source, identity, destination):
    """Never truncate a pre-existing file that merely has our lease filename."""
    if not path.exists() and not path.is_symlink():
        return
    _real(path)
    info = _identity(path)
    if info[2] > 32768:
        raise AcervoCleanError("A reserva existente possui formato desconhecido.")
    try:
        raw = path.read_bytes()
    except PermissionError:
        raise AcervoCleanError("Outro processo esta usando a reserva de limpeza.") from None
    if raw in (b"", b"0"):
        return
    try:
        values = json.loads(raw[1:].decode("utf-8")) if raw.startswith(b"0") else None
    except (ValueError, UnicodeError, RecursionError):
        values = None
    expected = {"policy": CLEANUP_POLICY, "source": str(source), "identity": list(identity), "output": str(destination)}
    if not isinstance(values, dict) or any(values.get(k) != v for k, v in expected.items()):
        raise AcervoCleanError("A reserva existente pertence a outro trabalho; nada foi substituido.")


def _sources(browser):
    with browser._connection(query_seconds=60) as (connection, settings):
        if settings.get("limpeza_politica"):
            phase = connection.execute("SELECT valor FROM configuracao WHERE chave='limpeza_fase'").fetchone()
            try:
                raw = settings.get("limpeza_resumo", "")
                previous = json.loads(raw) if isinstance(raw, str) and len(raw) <= 16384 else None
            except (ValueError, RecursionError):
                previous = None
            if (not phase or phase[0] != "complete" or not isinstance(previous, dict)
                    or previous.get("state") not in {"complete", "partial"}
                    or any(type(previous.get(key)) is not int or not 0 <= previous[key] <= MAX_ID for key in _COUNTERS)
                    or previous["removed_rows"] != sum(previous[key] for key in _REASONS.values())
                    or previous["processed_rows"] != previous["kept_rows"] + previous["removed_rows"] + previous["unreadable_rows"]
                    or previous["processed_rows"] != previous["source_rows"]):
                raise AcervoCleanError("A origem limpa possui resumo invalido ou ainda nao foi concluida; use o banco original preservado.")
            if previous["state"] == "partial" or previous["unreadable_rows"] > 0 or previous["gap_count"] > 0:
                raise AcervoCleanError("Esta copia ja omitiu intervalos da origem; use o banco original preservado para uma nova limpeza.")
        _lots, total, upper = browser._global_lots(connection, 0)
        rows = connection.execute("SELECT " + _SOURCE_COLUMNS + " FROM fontes ORDER BY id").fetchall()
        result = {}
        for row in rows:
            values = tuple(row)
            if (type(values[0]) is not int or not 0 < values[0] <= MAX_ID
                    or not all(isinstance(values[i], str) for i in (1, 3, 4, 5))
                    or values[5] not in STATES or type(values[6]) is not int
                    or not 0 <= values[6] <= MAX_ID
                    or any(values[i] is not None and not isinstance(values[i], str) for i in (2, 7, 8))):
                raise AcervoCleanError("Os controles das fontes estao inconsistentes.")
            result[values[0]] = values
        if total != upper or sum(row[6] for row in result.values()) != upper:
            raise AcervoCleanError("A contagem da origem nao corresponde aos lotes.")
    return result, upper


def _read_state(connection, source, identity, upper):
    if connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
        raise AcervoCleanError("O destino pertence a outro banco; nada foi substituido.")
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE type IN ('view','trigger') LIMIT 1").fetchone():
        raise AcervoCleanError("A copia possui esquema inesperado.")
    settings = dict(connection.execute("SELECT chave,valor FROM configuracao"))
    if (settings.get("formato") != "1" or settings.get("limpeza_politica") != CLEANUP_POLICY
            or settings.get("limpeza_origem") != str(source)
            or settings.get("limpeza_identidade") != _json(list(identity))):
        raise AcervoCleanError("O destino nao pertence a esta limpeza ou a origem mudou.")
    try:
        summary = json.loads(settings["limpeza_resumo"])
        phase = settings["limpeza_fase"]
        generation = settings["geracao"]
    except (KeyError, ValueError, RecursionError):
        raise AcervoCleanError("O checkpoint da limpeza nao pode ser lido.") from None
    if (not isinstance(summary, dict) or phase not in {"copying", "verifying", "complete"}
            or not isinstance(generation, str) or not generation.isascii() or not generation.isdigit()
            or any(type(summary.get(k)) is not int or not 0 <= summary[k] <= MAX_ID for k in _COUNTERS)
            or summary["source_rows"] != upper or summary["processed_rows"] > upper
            or summary["removed_rows"] != sum(summary[k] for k in _REASONS.values())
            or summary["processed_rows"] != summary["kept_rows"] + summary["removed_rows"] + summary["unreadable_rows"]
            or (summary["gap_count"] == 0) != (summary["unreadable_rows"] == 0)
            or phase != "copying" and summary["processed_rows"] != upper
            or summary.get("state") != (("partial" if summary["gap_count"] else "complete") if phase == "complete" else phase)
            or phase == "complete" and settings.get("verificada") != ("-1" if summary["gap_count"] else generation)):
        raise AcervoCleanError("Os contadores da limpeza nao sao coerentes.")
    expected_columns = {"id", "fonte_id", "ordem", "tabela_origem", "tipo", "dados", "conteudo", "id_original"}
    if not expected_columns.issubset({row[1] for row in connection.execute("PRAGMA table_info(registros)")}):
        raise AcervoCleanError("A copia nao possui as colunas de proveniencia.")
    _controls(connection, summary["kept_rows"])
    return settings, summary, phase


def _controls(connection, kept):
    total = connection.execute("SELECT COALESCE(SUM(linhas),0) FROM fontes").fetchone()[0]
    first = connection.execute("SELECT id FROM registros ORDER BY id LIMIT 1").fetchone()
    last = connection.execute("SELECT id FROM registros ORDER BY id DESC LIMIT 1").fetchone()
    minimum, maximum = (first[0] if first else None), (last[0] if last else None)
    lots_total, lots_max = connection.execute("SELECT COALESCE(SUM(linhas),0),COALESCE(MAX(ultimo_id),0) FROM lotes").fetchone()
    if (total != kept or lots_total != kept or lots_max != kept
            or (minimum, maximum) != ((1, kept) if kept else (None, None))):
        raise AcervoCleanError("As linhas e os controles da copia divergiram.")


def _save(connection, summary, phase):
    connection.executemany("UPDATE configuracao SET valor=? WHERE chave=?", (
        (_json(summary), "limpeza_resumo"), (phase, "limpeza_fase")))


def _open_output(path, source, identity, sources, upper, cache_mib, lease):
    existed = path.exists()
    _sidecars(path, creating=not existed)
    if existed:
        _manifest(lease, source, identity, path)
        with path.open("rb") as stream:
            header = stream.read(100)
        if len(header) != 100 or header[:16] != b"SQLite format 3\0" or int.from_bytes(header[68:72], "big") != APPLICATION_ID:
            raise AcervoCleanError("O destino existente nao e uma copia desta limpeza.")
        # The durable lease binds its inode and source before hot-journal recovery.
        connection = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=30)
    else:
        connection = _open_database(path, path.parent, cache_mib=cache_mib, encoding="auto")
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA mmap_size=0")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=EXTRA")
        connection.execute(f"PRAGMA cache_size=-{cache_mib * 1024}")
        connection.execute("PRAGMA temp_store=FILE")
        if not existed:
            summary = {key: 0 for key in _COUNTERS}
            summary.update(source_rows=upper, state="copying")
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("ALTER TABLE registros ADD COLUMN id_original INTEGER")
                connection.execute("CREATE TABLE _limpeza_lacunas(primeiro_id INTEGER PRIMARY KEY,ultimo_id INTEGER NOT NULL,motivo TEXT NOT NULL)")
                connection.executemany("INSERT INTO configuracao VALUES(?,?)", (
                    ("limpeza_politica", CLEANUP_POLICY), ("limpeza_origem", str(source)),
                    ("limpeza_identidade", _json(list(identity))), ("limpeza_fase", "copying"),
                    ("limpeza_resumo", _json(summary))))
                connection.executemany("INSERT INTO fontes(" + _SOURCE_COLUMNS + ") VALUES(?,?,?,?,?,?,?,?,?)",
                                       ((*row[:6], 0, *row[7:]) for row in sources.values()))
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            _manifest(lease, source, identity, path, create=True)
        _read_state(connection, source, identity, upper)
        return connection
    except BaseException:
        connection.close()
        raise


def _window(window, previous, upper, sources):
    position, scanned = window.get("cursor_position"), window.get("scanned_rows")
    if (type(position) is not int or not previous <= position <= upper
            or type(scanned) is not int or not 0 <= scanned <= MAX_ID
            or window.get("upper_id") != upper or window.get("total_records") != upper
            or bool(window.get("has_more")) != (position < upper)
            or position == previous and position < upper):
        raise AcervoCleanError("A origem nao avancou de forma consistente.")
    ranges, gap_rows, end = [], 0, previous
    for entry in window.get("skipped_ranges", []):
        first, last = entry.get("from_id"), entry.get("to_id")
        if (type(first) is not int or type(last) is not int or not end < first <= last <= position
                or entry.get("reason") != "unreadable"):
            raise AcervoCleanError("Os intervalos nao lidos possuem limites invalidos.")
        ranges.append((first, last, "unreadable"))
        gap_rows += last - first + 1
        end = last
    if scanned + gap_rows != position - previous:
        raise AcervoCleanError("A contagem de leitura e os intervalos nao lidos divergiram.")
    kept, removals, previous_id = [], Counter(), previous
    rows = window.get("records", [])
    if not isinstance(rows, list) or len(rows) != scanned:
        raise AcervoCleanError("A leitura completa nao retornou todos os registros confirmados.")
    for row in rows:
        identifier, source_id = row.get("id"), row.get("source_id")
        data, content = row.get("data"), row.get("content")
        old_id = row.get("id_original", identifier)
        if (type(identifier) is not int or not previous_id < identifier <= position
                or source_id not in sources or type(source_id) is not int
                or type(row.get("ordinal")) is not int or not 0 < row["ordinal"] <= MAX_ID
                or not isinstance(row.get("table"), str) or not isinstance(row.get("type"), str)
                or "data" not in row or data is not None and not isinstance(data, str)
                or "content" not in row or content is not None and not isinstance(content, bytes)
                or type(old_id) is not int or not 0 < old_id <= MAX_ID
                or type(row.get("binary_bytes")) is not int
                or row["binary_bytes"] != (len(content) if content is not None else 0)
                or any(first <= identifier <= last for first, last, _ in ranges)):
            raise AcervoCleanError("Uma linha da origem possui representacao inconsistente.")
        previous_id = identifier
        source = sources[source_id]
        reason = hidden_record_reason(data, row["binary_bytes"], source_rows=source[6],
                                    source_format=source[4], ordinal=row["ordinal"],
                                    has_binary=content is not None, record_type=row["type"])
        if reason:
            removals[_REASONS[reason]] += 1
        else:
            kept.append((source_id, row["ordinal"], row["table"], row["type"], data, content, old_id))
    return position, scanned, ranges, gap_rows, kept, removals


def _verify(connection, summary, browser, progress):
    _emit(progress, "verifying_clean_database", **summary)
    connection.execute("BEGIN")
    try:
        _controls(connection, summary["kept_rows"])
        finding = connection.execute("PRAGMA quick_check(1)").fetchall()
        if [row[0] for row in finding] != ["ok"]:
            raise AcervoCleanError("A copia nao passou na verificacao de integridade; original preservado.")
        browser._guard()
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


def clean_acervo(database, output, *, cache_mib=1024, batch_size=20000,
                 batch_mib=32, progress=None):
    """Create a physically cleaned, dense-ID copy; never replace the original."""
    _positive(cache_mib, 65536)
    _positive(batch_size, 200000)
    _positive(batch_mib, 256)
    source, destination = _real(Path(database).absolute()), _real(Path(output).absolute())
    _separate_namespaces(source, destination)
    browser = AcervoBrowser(source)
    sources, upper = _sources(browser)
    identity = browser._guard()[1]
    destination.parent.mkdir(parents=True, exist_ok=True)
    _real(destination)
    lease = Path(str(destination) + ".build.lock")
    _lease_marker(lease, source, identity, destination)
    started = monotonic()
    with _writer_lock(lease), closing(_open_output(destination, source, identity, sources, upper, cache_mib, lease)) as connection:
        _settings, summary, phase = _read_state(connection, source, identity, upper)
        _emit(progress, "clean_starting", **summary)
        if phase == "complete":
            browser._guard()
            _emit(progress, "clean_already_complete", **summary)
            return summary
        while phase == "copying":
            window = browser.copy_batch(after_id=summary["processed_rows"], limit=batch_size,
                                         batch_mib=batch_mib, seconds=60)
            position, scanned, gaps, unreadable, rows, removed = _window(window, summary["processed_rows"], upper, sources)
            updated = dict(summary, processed_rows=position, kept_rows=summary["kept_rows"] + len(rows),
                           removed_rows=summary["removed_rows"] + sum(removed.values()),
                           unreadable_rows=summary["unreadable_rows"] + unreadable,
                           gap_count=summary["gap_count"] + len(gaps))
            for key, count in removed.items():
                updated[key] += count
            connection.execute("BEGIN IMMEDIATE")
            try:
                first_new = summary["kept_rows"] + 1
                connection.executemany("INSERT INTO registros(id,fonte_id,ordem,tabela_origem,tipo,dados,conteudo,id_original) VALUES(?,?,?,?,?,?,?,?)",
                                       ((first_new + offset, *row) for offset, row in enumerate(rows)))
                counts = Counter(row[0] for row in rows)
                connection.executemany("UPDATE fontes SET linhas=linhas+? WHERE id=?", ((count, owner) for owner, count in counts.items()))
                lots = []
                for offset, row in enumerate(rows):
                    identifier, owner = first_new + offset, row[0]
                    if lots and lots[-1][0] == owner:
                        lots[-1][2] = identifier
                        lots[-1][3] += 1
                    else:
                        lots.append([owner, identifier, identifier, 1, '{"limpeza":true}'])
                connection.executemany("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(?,?,?,?,?)", lots)
                connection.executemany("INSERT INTO _limpeza_lacunas VALUES(?,?,?)", gaps)
                connection.execute("UPDATE configuracao SET valor=CAST(valor AS INTEGER)+1 WHERE chave='geracao'")
                if position == upper:
                    updated["removed_sources"] = connection.execute("SELECT COUNT(*) FROM fontes WHERE linhas=0").fetchone()[0]
                    connection.execute("DELETE FROM fontes WHERE linhas=0")
                    phase, updated["state"] = "verifying", "verifying"
                _save(connection, updated, phase)
                browser._guard()
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            summary = updated
            elapsed = monotonic() - started
            _emit(progress, "clean_rows_committed", **summary,
                  percentual_ids=round(position * 100 / upper, 4) if upper else 100.0,
                  segundos=round(elapsed, 1))
        _verify(connection, summary, browser, progress)
        summary = dict(summary, state="partial" if summary["gap_count"] else "complete")
        connection.execute("BEGIN IMMEDIATE")
        try:
            _save(connection, summary, "complete")
            connection.execute("UPDATE configuracao SET valor=? WHERE chave='estado'", ("limpo_parcial" if summary["gap_count"] else "limpo",))
            connection.execute("UPDATE configuracao SET valor=CASE WHEN ? THEN '-1' ELSE (SELECT valor FROM configuracao WHERE chave='geracao') END WHERE chave='verificada'", (bool(summary["gap_count"]),))
            browser._guard()
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        _emit(progress, "clean_complete", **summary)
        return summary
