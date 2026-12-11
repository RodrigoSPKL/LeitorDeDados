"""Complete filtered exports through the real authenticated common entry point."""
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pypdf import PdfReader

from leitor_dados.portal_gateway import create_portal_gateway
from tests.test_portal_api import KEY, FakeSearch


class PagedPeople(FakeSearch):
    total = 121

    def search(self, filters, limit=25, cursor=None):
        self.calls.append((dict(filters), limit, cursor))
        start = int(cursor or 0)
        end = min(start + limit, self.total)
        return {'people': [{**self.people[0], 'nome': f'PESSOA FICTÍCIA {i}'} for i in range(start, end)],
                'has_more': end < self.total, 'next_cursor': str(end) if end < self.total else None}


class PagedArchive:
    def __init__(self):
        self.calls = []
        self.partial = False
        self.fail = False

    def global_search(self, q, after_id=0, limit=25):
        self.calls.append((q, after_id, limit))
        if self.fail:
            raise OSError('PRIVATE_SOURCE_ERROR')
        end = min(after_id + limit, 61)
        return {'records': [{'id': i + 1, 'source_id': 2, 'type': 'registro',
                             'data_preview': json.dumps({'nome': f'ARQUIVO FICTÍCIO {i}'}),
                             'source': {'id': 2, 'path': 'fictitious.csv'}} for i in range(after_id, end)],
                'has_more': end < 61, 'next_after_id': end if end < 61 else None, 'upper_id': 61,
                'index': {'state': 'partial' if self.partial else 'ready', 'gap_count': int(self.partial)}}


class CompleteExportTests(unittest.TestCase):
    def setUp(self):
        self.people, self.archive = PagedPeople(), PagedArchive()
        self.client = TestClient(create_portal_gateway(api_key=KEY, integration_key=KEY + '_API',
                                                      store=self.people, acervo_store=self.archive))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def call(self, action, data=None, native=False):
        return self.client.post('/api/portal' if native else '/web/portal',
                                json={'acao': action, 'dados': data or {}},
                                headers={'X-API-Key': KEY + '_API'} if native else {})

    def login(self):
        self.assertEqual(self.call('auth.entrar', {'api_key': KEY}).status_code, 200)

    def export(self, **options):
        return self.call('resultados.exportar', {'format': 'xlsx', 'filters': {'q': 'FICTITIOUS'},
                                               'archive_query': 'FICTITIOUS', 'scope': 'search',
                                               'limit': None, **options})

    def workbook(self, response):
        self.assertEqual(response.status_code, 200, response.content[:200])
        book = load_workbook(BytesIO(response.content), read_only=True)
        self.addCleanup(book.close)
        return book

    def test_export_starts_at_first_page_and_includes_both_complete_searches(self):
        self.login()
        book = self.workbook(response := self.export())
        result = list(book['Resultados 1'].values)
        self.assertEqual(len(result), 183)
        self.assertEqual(response.headers['X-Exported-Records'], '182')
        self.assertEqual(result[1][1], 'PESSOA FICTÍCIA 0')
        self.assertEqual(result[-1][1], 'ARQUIVO FICTÍCIO 60')
        self.assertEqual([call[2] for call in self.people.calls], [None, '100'])
        self.assertEqual([call[1] for call in self.archive.calls], [0, 50])
        self.assertTrue(all(call[0]['q'] == 'FICTITIOUS' for call in self.people.calls))
        self.assertTrue(all(call[0] == 'FICTITIOUS' for call in self.archive.calls))

    def test_requested_quantity_counts_from_start_instead_of_current_ui_page(self):
        self.login()
        book = self.workbook(response := self.export(limit=7))
        self.assertEqual(len(list(book['Resultados 1'].values)), 8)
        self.assertEqual(response.headers['X-Exported-Records'], '7')
        self.assertEqual(self.people.calls[0][2], None)
        self.assertEqual(self.archive.calls, [])

    def test_pdf_includes_last_result_and_complete_record_count(self):
        self.login()
        response = self.export(format='pdf')
        self.assertEqual(response.status_code, 200, response.content[:200])
        text = '\n'.join(page.extract_text() for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn('ARQUIVO FICTÍCIO 60', text)
        self.assertIn('Total exportado: 182', text)
        self.assertEqual(response.headers['X-Exported-Records'], '182')

    def test_authentication_and_validation_apply_before_search_or_export(self):
        self.assertEqual(self.export().status_code, 401)
        self.assertNotIn('exportacao_unificada', self.call('status').json())
        self.assertEqual(self.people.calls, [])
        self.login()
        self.assertTrue(self.call('status').json()['exportacao_unificada']['formats']['xlsx']['allow_all'])
        for options in ({'filters': {}}, {'archive_query': 'DIFFERENT'}, {'limit': 0}, {'limit': True}):
            self.assertIn(self.export(**options).status_code, (400, 422))
        self.assertEqual(self.people.calls, [])
        self.assertEqual(self.archive.calls, [])

    def test_failure_aborts_download_and_releases_export_slot(self):
        self.login()
        self.archive.fail = True
        response = self.export()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('content-disposition', response.headers)
        self.assertNotIn('PRIVATE_SOURCE_ERROR', response.text)
        self.archive.fail = False
        self.assertEqual(self.export(limit=1).status_code, 200)

    def test_partial_coverage_is_reported_in_workbook_and_response(self):
        self.login()
        self.archive.partial = True
        book = self.workbook(response := self.export())
        self.assertEqual(response.headers['X-Export-Coverage'], 'partial')
        self.assertTrue(any('Parcial' in str(row) for row in book['Resumo'].values))

    def test_excel_splits_sheets_without_losing_or_duplicating_records(self):
        self.login()
        with patch('leitor_dados.portal_result_exports.EXCEL_ROWS', 40):
            book = self.workbook(response := self.export())
        result = [row for sheet in book if sheet.title != 'Resumo'
                  for row in list(sheet.values)[1:]]
        self.assertEqual(len(result), 182)
        self.assertEqual(len([sheet for sheet in book if sheet.title != 'Resumo']), 5)

    def test_native_export_requires_both_key_and_session(self):
        body = {'format': 'xlsx', 'filters': {'q': 'FICTITIOUS'}, 'limit': 1}
        self.assertEqual(self.call('resultados.exportar', body, native=True).status_code, 401)
        self.assertEqual(self.call('auth.entrar', native=True).status_code, 200)
        self.assertEqual(self.call('resultados.exportar', body, native=True).status_code, 200)

    def test_all_is_not_silently_capped_at_old_ten_thousand_person_limit(self):
        self.login()
        self.people.total = 10001
        book = self.workbook(response := self.export())
        self.assertEqual(sum(1 for _ in book['Resultados 1'].values), 10063)
        self.assertEqual(response.headers['X-Exported-Records'], '10062')

    def test_empty_archive_window_with_a_next_cursor_does_not_stop_export(self):
        self.login()
        original = self.archive.global_search

        def search(q, after_id=0, limit=25):
            if after_id == 0:
                return {'records': [], 'has_more': True, 'next_after_id': 20, 'upper_id': 61}
            return original(q, after_id, limit)

        self.archive.global_search = search
        book = self.workbook(response := self.export())
        self.assertEqual(response.headers['X-Exported-Archive'], '41')
        self.assertEqual(list(book['Resultados 1'].values)[-1][1], 'ARQUIVO FICTÍCIO 60')


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class ExportFrontendTests(unittest.TestCase):
    def test_real_export_functions_request_full_filter_instead_of_loaded_page(self):
        source = Path(__file__).resolve().parents[1] / 'leitor_dados/static/portal.js'
        script = r'''
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[2], 'utf8');
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {value:'50', checked:true, hidden:false, disabled:false,
    style:{setProperty(){}}, setAttribute(){}, querySelector:()=>({value:'xlsx'}), querySelectorAll:()=>[]});
  return elements.get(id);
};
const calls = [];
let downloaded = false;
const context = {AbortController, Blob, Uint8Array, Date, Number, Boolean, String, console,
  $:element, numberFormat:new Intl.NumberFormat('pt-BR'), EXPORT_ACTION:'resultados.exportar',
  state:{signedIn:true, filters:{q:'FICTITIOUS'}, generation:3, people:[{}], exportController:null},
  archive:{job:{phase:'complete', records:[{}]}},
  canExportResults:()=>true, serverExportCapability:()=>({max:999999,allowAll:true}),
  ensureExportQuantityControls:()=>({quantity:element('quantity'),all:element('all')}),
  searchExportTotals:()=>({peopleLoaded:25, archiveLoaded:25, loaded:50, exact:null,completeInMemory:false}),
  renderExportSearchTotals(){}, archiveQuery:filters=>({query:filters.q}), closeDialog(){},
  document:{body:{append(){}}},
  node:()=>({click(){downloaded=true;},remove(){}}),
  URL:{createObjectURL:()=> 'blob:test',revokeObjectURL(){}},setTimeout:fn=>fn(),
  call:async(action,body)=>{calls.push({action,body});return {ok:true,
    headers:{get:key=>({'Content-Type':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','X-Exported-Records':'182'})[key]??null},
    blob:async()=>new Blob([new Uint8Array([0x50,0x4b,3,4,0])])};}
};
const settings = source.slice(source.indexOf('  function exportSettings()'), source.indexOf('  function exportXml('));
const exporting = source.slice(source.indexOf('  async function exportResults()'), source.indexOf('  async function refreshExportCapability()'));
vm.runInNewContext(settings + exporting, context);
(async()=>{
  assert.equal(context.exportSettings().remote,true);
  await context.exportResults();
  assert.equal(downloaded,true);
  assert.equal(calls.length,1);
  assert.equal(calls[0].action,'resultados.exportar');
  assert.equal(calls[0].body.limit,null);
  assert.equal(calls[0].body.scope,'search');
  assert.equal(calls[0].body.filters.q,'FICTITIOUS');
  assert.equal(calls[0].body.archive_query,'FICTITIOUS');
  assert.equal('cursor' in calls[0].body,false);
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result = subprocess.run([shutil.which('node'), '-', str(source)], input=script,
                                capture_output=True, text=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
