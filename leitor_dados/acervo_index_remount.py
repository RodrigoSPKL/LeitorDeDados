"""Explicitly rebind an existing index after a known remount of its source.

This checks control metadata, not the contents of every original record. A first
legacy rebind requires an explicit operator acknowledgement of the same source.
The original is always opened read-only; only the index binding is changed.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from .acervo_browser import AcervoBrowser, MAX_CACHED_LOTS
from .acervo_diagnostics import _identity, _real
from .acervo_index_build import (AcervoIndexBuildError, _identify, _separate_namespaces,
                                 _sidecars, _stats, _writer_lock)
from .acervo_search_index import read_index_metadata
from .contacts_import import _sync_directory


def _read_index(path):
    _identify(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as con:
        con.execute('PRAGMA trusted_schema=OFF')
        con.execute('PRAGMA query_only=ON')
        return read_index_metadata(con)


def _controls(browser, con):
    plan = browser._plan(con)
    if plan is None:
        raise AcervoIndexBuildError('Metadados excedem o limite desta revalidacao; nada foi refeito.')
    config = con.execute("SELECT chave,valor FROM configuracao WHERE chave IN "
                         "('formato','raiz','estado','geracao','verificada',"
                         "'limpeza_politica','limpeza_resumo') ORDER BY chave").fetchall()
    schema = con.execute('SELECT type,name,tbl_name,rootpage,sql FROM sqlite_schema '
                         'ORDER BY type,name LIMIT 65').fetchall()
    sources = con.execute('SELECT id,linhas,substr(formato,1,129),substr(estado,1,129) '
                          'FROM fontes ORDER BY id LIMIT ?',
                          (MAX_CACHED_LOTS + 1,)).fetchall()
    if (len(schema) > 64 or len(sources) > MAX_CACHED_LOTS
            or any(isinstance(value, str) and len(value) > 128 for row in sources for value in row)
            or any(isinstance(value, str) and len(value) > 16384
                   for row in (*config, *schema, *sources) for value in row)):
        raise AcervoIndexBuildError('Metadados excedem o limite desta revalidacao; nada foi refeito.')
    with browser.database.open('rb') as stream:
        header = stream.read(100)
    payload = json.dumps([list(map(tuple, config)), list(map(tuple, schema)),
                          list(map(tuple, sources)), plan], ensure_ascii=True,
                         separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(header + payload).hexdigest(), plan[3]


def _compatible(meta, source, identity, upper):
    if meta['source_path'] != str(source):
        raise AcervoIndexBuildError('O caminho da origem mudou; use a mesma origem do indice.')
    if meta['source_identity'][2:] != list(identity[2:]):
        raise AcervoIndexBuildError('Tamanho ou data da origem mudou; preserve este indice.')
    if meta['upper_id'] != upper:
        raise AcervoIndexBuildError('Os contadores da origem nao correspondem ao indice; preserve os arquivos.')


def revalidate_acervo_index(database, index, *, accept_remount=False):
    """Keep all postings/checkpoints; change identity only for a known remount.

    Size, timestamp, source path, Unicode version, schemas and lot counters must
    match. On later rebinds the stored control fingerprint must also match. These
    checks are deliberately not advertised as a checksum of the whole database.
    """
    source, destination = _real(Path(database)), _real(Path(index))
    _separate_namespaces(source, destination)
    index_identity = _identity(destination)
    _sidecars(destination)
    original = _read_index(destination)
    browser = AcervoBrowser(source)
    source, identity = browser._guard()
    if original['source_identity'] != list(identity) and not accept_remount:
        raise AcervoIndexBuildError('Para a remontagem conhecida do mesmo arquivo, use --aceitar-remontagem.')
    # Use the same writer lease as the index builder, never its source database.
    with _writer_lock(Path(str(destination) + '.build.lock')):
        if _identity(destination) != index_identity:
            raise AcervoIndexBuildError('O indice mudou durante a revalidacao; tente novamente.')
        with browser._connection(query_seconds=60) as (con, _settings):
            fingerprint, upper = _controls(browser, con)
            meta = _read_index(destination)
            if meta != original:
                raise AcervoIndexBuildError('O indice mudou durante a revalidacao; tente novamente.')
            _compatible(meta, source, identity, upper)
            previous_fingerprint = meta.get('remount_controls_sha256')
            if previous_fingerprint is not None and previous_fingerprint != fingerprint:
                raise AcervoIndexBuildError('Os metadados da origem mudaram; preserve este indice.')
            if meta['source_identity'] == list(identity):
                return {'stage': 'index_remount_verified', 'already_current': True,
                        'metadata_only': True, **_stats(meta)}
            with closing(sqlite3.connect(destination.as_uri() + '?mode=rw', uri=True,
                                         isolation_level=None, timeout=1)) as writer:
                writer.execute('PRAGMA trusted_schema=OFF')
                writer.execute('PRAGMA synchronous=FULL')
                writer.execute('BEGIN IMMEDIATE')
                try:
                    if read_index_metadata(writer) != meta:
                        raise AcervoIndexBuildError('O indice mudou; nenhuma identidade sera substituida.')
                    changes = {
                        'remount_previous_identity': json.dumps(meta['source_identity'], separators=(',', ':')),
                        'remount_controls_sha256': fingerprint,
                        'remount_checked_at': datetime.now(timezone.utc).isoformat(),
                        'source_identity': json.dumps(list(identity), separators=(',', ':')),
                    }
                    writer.executemany('INSERT INTO meta(key,value) VALUES(?,?) '
                                       'ON CONFLICT(key) DO UPDATE SET value=excluded.value', changes.items())
                    # Keep size/schema limits valid after adding provenance fields.
                    updated = read_index_metadata(writer)
                    if browser._guard()[1] != identity or _identity(destination)[:2] != index_identity[:2]:
                        raise AcervoIndexBuildError('Um arquivo mudou; revalidacao cancelada.')
                    writer.execute('COMMIT')
                except BaseException:
                    if writer.in_transaction:
                        writer.execute('ROLLBACK')
                    raise
        _sync_directory(destination.parent)
    return {'stage': 'index_remount_verified', 'already_current': False,
            'metadata_only': True, **_stats(updated)}
