from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.test_financial_events import event

ROOT = Path(__file__).resolve().parents[1]


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def request(operation, payload):
    return {'contract': 'FinancialResearchRequestV1', 'schema_version': '1.0.0', 'request_id': 'synthetic-request',
            'operation': operation, 'input_hash': digest(payload), 'as_of': '2024-06-01T00:00:00+08:00', 'payload': payload}


def monthly_import(format='json', market='TWSE'):
    row = {'出表日期': '1130517', '資料年月': '11304', '公司代號': '9999', '公司名稱': 'SYNTHETIC',
           '營業收入-當月營收': '1,200', '營業收入-去年同月增減(%)': '-2.5'}
    if format == 'json': text = json.dumps([row], ensure_ascii=False)
    elif format == 'csv': text = ','.join(row)+'\n'+','.join('"'+x+'"' for x in row.values())+'\n'
    else: text = '<table><tr>'+''.join('<th>'+x+'</th>' for x in row)+'</tr><tr>'+''.join('<td>'+x+'</td>' for x in row.values())+'</tr></table>'
    return {'source_id': market.lower()+'_monthly_revenue', 'format': format, 'text': text,
            'raw_sha256': hashlib.sha256(text.encode()).hexdigest(),
            'url': 'https://openapi.twse.com.tw/v1/opendata/t187ap05_L' if market == 'TWSE' else 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O',
            'first_seen_at': '2024-05-17T09:00:00+08:00', 'retrieved_at': '2024-05-17T09:00:00+08:00',
            'context': {'issuers': {'9999': {'identity': 'SYNTHETIC-LEGAL-ENTITY-1'}}, 'scope': 'consolidated',
                        'currency': 'TWD', 'unit': 'thousand_TWD', 'assurance': 'preliminary'}}


def preliminary_import(title='SYNTHETIC ONE', value='-1.5', **fields):
    item = monthly_import()
    row = {'公司代號': '9999', '主旨': title, '發言日期': '113/05/15', '基本每股盈餘（元）': value, **fields}
    item.update(source_id='mops_preliminary_results', text=json.dumps([row], ensure_ascii=False),
                url='https://mops.twse.com.tw/mops/web/t05st01')
    item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
    item['context'].update(market='TWSE', period=event()['period'], basis_period='ytd')
    return item


def document_event(index):
    item = event(); item.update(event_id='synthetic-event-'+str(index), source_event_id='synthetic-document-'+str(index))
    raw = json.loads(item['sources'][0]['raw_text']); raw['synthetic_document'] = index
    item['sources'][0]['raw_text'] = json.dumps(raw)
    item['sources'][0]['raw_sha256'] = hashlib.sha256(item['sources'][0]['raw_text'].encode()).hexdigest()
    return item


class FinancialApiTests(unittest.TestCase):
    def module(self):
        self.assertIsNotNone(importlib.util.find_spec('core.financial_research_api'), 'financial request contract is missing')
        return importlib.import_module('core.financial_research_api')

    def execute(self, operation, payload): return self.module().execute(request(operation, payload))

    def test_contract_identity_hash_and_explicit_capabilities(self):
        response = self.execute('health', {})
        for key in ['request_id', 'operation', 'input_hash', 'as_of']:
            self.assertEqual(response[key], request('health', {})[key])
        self.assertEqual(response['contract'], 'FinancialResearchResultV1')
        self.assertEqual(response['result_hash'], digest({k: v for k, v in response.items() if k != 'result_hash'}))
        self.assertEqual(response['result']['capabilities']['operations'], ['health', 'normalize', 'sync'])
        self.assertFalse(response['result']['capabilities']['models'])

    def test_normalize_roundtrip_and_rejected_records_have_traceable_errors(self):
        response = self.execute('normalize', {'records': [event()], 'mode': 'historical_replay'})
        self.assertEqual(response['status'], 'succeeded')
        self.assertEqual(len(response['result']['events']), 1)
        invalid = event(); invalid['issuer']['market'] = 'UNKNOWN'
        response = self.execute('normalize', {'records': [event(), invalid], 'mode': 'historical_replay'})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(response['result']['rejected'][0]['index'], 1)
        self.assertTrue(response['errors'])

    def test_malformed_embedded_sources_cannot_poison_a_partial_result_registry(self):
        mutations = [lambda source: source.update(media_type='application/pdf'),
                     lambda source: source.update(media_type='application/octet-stream'),
                     lambda source: source.update(unexpected='SYNTHETIC unsupported metadata')]
        for variant, mutate in enumerate(mutations):
            with self.subTest(variant=variant):
                good = event(); invalid = event()
                invalid.update(event_id='synthetic-invalid-event', source_event_id='synthetic-invalid-document')
                source = invalid['sources'][0]; raw = json.loads(source['raw_text'])
                raw['synthetic_source_variant'] = variant
                source['raw_text'] = json.dumps(raw)
                source['raw_sha256'] = hashlib.sha256(source['raw_text'].encode()).hexdigest()
                mutate(source)
                try:
                    response = self.execute('normalize', {'records': [good, invalid]})
                except ValueError as error:
                    self.fail('A malformed source escaped per-record isolation: '+str(error))
                self.assertEqual(response['status'], 'blocked')
                self.assertEqual([row['event_id'] for row in response['result']['events']], [good['event_id']])
                self.assertEqual([row['index'] for row in response['result']['rejected']], [1])
                self.assertEqual(response['errors'], response['result']['rejected'])
                self.assertEqual([row['raw_sha256'] for row in response['result']['sources']],
                                 [good['sources'][0]['raw_sha256']])
                self.module().validate_schema(response, 'result')

    def test_valid_raw_sources_survive_other_canonical_record_rejections(self):
        good = event(); invalid = event()
        source = invalid['sources'][0]; raw = json.loads(source['raw_text'])
        raw['synthetic_note'] = 'SYNTHETIC rejected business record with valid source metadata'
        source['raw_text'] = json.dumps(raw)
        source['raw_sha256'] = hashlib.sha256(source['raw_text'].encode()).hexdigest()
        invalid['status'] = 'invalid-status'
        response = self.execute('normalize', {'records': [good, invalid]})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(len(response['result']['events']), 1)
        self.assertEqual([row['index'] for row in response['result']['rejected']], [1])
        self.assertEqual({row['raw_sha256'] for row in response['result']['sources']},
                         {good['sources'][0]['raw_sha256'], source['raw_sha256']})

    def test_shared_and_embedded_sources_require_the_same_public_https_semantics(self):
        urls = ['file:///C:/untrusted-source', 'https://localhost/private', 'http://127.0.0.1/private',
                'https://user:secret@ir.example.com/private', 'https://ir.example.com/document#fragment']
        for url in urls:
            with self.subTest(url=url, location='shared'):
                item = document_event(2); source = deepcopy(item['sources'][0]); source['url'] = url
                item['sources'][0]['raw_text'] = None
                with patch('requests.get', side_effect=AssertionError('References must never be fetched')):
                    with self.assertRaises(ValueError):
                        self.execute('normalize', {'records': [item], 'sources': [source]})
                    with self.assertRaises(ValueError):
                        self.execute('normalize', {'records': [item], 'sources': [document_event(2)['sources'][0], source]})
            with self.subTest(url=url, location='embedded'):
                with patch('requests.get', side_effect=AssertionError('References must never be fetched')):
                    invalid = document_event(3); invalid['sources'][0]['url'] = url
                    response = self.execute('normalize', {'records': [event(), invalid]})
                self.assertEqual(response['status'], 'blocked')
                self.assertEqual([row['index'] for row in response['result']['rejected']], [1])
                self.assertEqual(len(response['result']['events']), 1)
                self.assertEqual([row['url'] for row in response['result']['sources']], [event()['sources'][0]['url']])

    def test_source_utf8_byte_limit_applies_before_registry_mutation(self):
        item = document_event(2); source = item['sources'][0]
        raw = json.loads(source['raw_text']); raw['synthetic_padding'] = '漢' * (4*1024*1024//3)
        source['raw_text'] = json.dumps(raw, ensure_ascii=False)
        source['raw_sha256'] = hashlib.sha256(source['raw_text'].encode()).hexdigest()
        self.assertGreater(len(source['raw_text'].encode()), 4*1024*1024)
        self.assertLess(len(source['raw_text']), 4*1024*1024)
        response = self.execute('normalize', {'records': [event(), item]})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(len(response['result']['events']), 1)
        self.assertEqual([row['raw_sha256'] for row in response['result']['sources']], [event()['sources'][0]['raw_sha256']])
        reference = deepcopy(item); reference['sources'][0]['raw_text'] = None
        with self.assertRaisesRegex(ValueError, '4 MiB'):
            self.execute('normalize', {'records': [reference], 'sources': [source]})

    def test_eighty_and_eighty_one_distinct_documents_normalize_and_replay(self):
        for count in (80, 81):
            with self.subTest(count=count):
                try:
                    response = self.execute('normalize', {'records': [document_event(index) for index in range(count)]})
                except ValueError as error:
                    self.fail('Valid source archive failed after normalization: '+str(error))
                self.assertEqual(response['status'], 'succeeded', response['errors'])
                self.assertEqual(len(response['result']['events']), count)
                self.assertEqual(len(response['result']['sources']), count)
                replay = self.execute('normalize', {'records': response['result']['events'], 'sources': response['result']['sources']})
                self.assertEqual(replay['result']['events'], response['result']['events'])

    def test_two_thousand_source_archive_and_duplicate_hashes_fit_the_same_replay_budget(self):
        count = 2000
        try:
            response = self.execute('normalize', {'records': [document_event(index) for index in range(count)]})
        except ValueError as error:
            self.fail('The archival source budget must support 2000 documents: '+str(error))
        self.assertEqual(response['status'], 'succeeded', response['errors'])
        self.assertEqual(len(response['result']['sources']), count)
        full_replay = self.execute('normalize', {'records': response['result']['events'], 'sources': response['result']['sources']})
        self.assertEqual(full_replay['status'], 'succeeded', full_replay['errors'])
        self.assertEqual(full_replay['result']['events'], response['result']['events'])
        duplicate = deepcopy(response['result']['events'][0])
        replay = self.execute('normalize', {'records': [duplicate, deepcopy(duplicate)], 'sources': response['result']['sources']})
        self.assertEqual(replay['status'], 'succeeded', replay['errors'])
        self.assertEqual(len(replay['result']['events']), 1)
        self.assertEqual(len(replay['result']['sources']), count)

    def test_source_budget_counts_valid_evidence_from_rejected_records_and_blocks_overflow(self):
        invalid = document_event(0); invalid['status'] = 'invalid-status'
        extra = document_event(2000)['sources'][0]; extra['source_id'] = 'synthetic-extra-source'
        invalid['sources'].append(extra)
        records = [invalid] + [document_event(index) for index in range(1, 2000)]
        try:
            response = self.execute('normalize', {'records': records})
        except ValueError as error:
            self.fail('Source overflow must retain an explicit partial result: '+str(error))
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(len(response['result']['events']), 1998)
        self.assertEqual(len(response['result']['sources']), 2000)
        self.assertEqual([(row['index'], row['code']) for row in response['result']['rejected']],
                         [(0, 'INVALID_RECORD'), (1999, 'SOURCE_CAPACITY_EXCEEDED')])
        self.assertIn(extra['raw_sha256'], {row['raw_sha256'] for row in response['result']['sources']})
        self.assertTrue(any('source' in gap.lower() and 'capacity' in gap.lower()
                            for row in response['result']['coverage'] for gap in row['gaps']))

    def test_malformed_oversized_source_collection_cannot_bypass_the_aggregate_budget(self):
        invalid = document_event(1)
        invalid['sources'] = [document_event(index)['sources'][0] for index in range(1, 2002)]
        response = self.execute('normalize', {'records': [document_event(0), invalid]})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(len(response['result']['events']), 1)
        self.assertEqual(len(response['result']['sources']), 2000)
        self.assertEqual([(row['index'], row['code']) for row in response['result']['rejected']],
                         [(1, 'SOURCE_CAPACITY_EXCEEDED')])

    def test_fetch_interruption_reaps_the_real_owned_child_and_closes_pipes(self):
        self.module(); sources = importlib.import_module('core.financial_sources')
        real_popen = subprocess.Popen; children = []; original_communicate = []
        def interrupted_worker(*args, **kwargs):
            child = real_popen([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)
            children.append(child); communicate = child.communicate; original_communicate.append(communicate)
            calls = 0
            def interrupted(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    self.assertIsNone(child.poll(), 'The real owned child must still be running before interruption')
                    try:
                        communicate(timeout=.05)
                    except subprocess.TimeoutExpired:
                        raise KeyboardInterrupt('SYNTHETIC cancellation after pipe readers started')
                    self.fail('The real owned worker unexpectedly finished before interruption')
                return communicate(*args, **kwargs)
            child.communicate = interrupted
            return child
        try:
            with patch.object(sources.subprocess, 'Popen', side_effect=interrupted_worker):
                with self.assertRaises(KeyboardInterrupt):
                    sources.fetch_official('twse_monthly_revenue', timeout=2)
            self.assertIsNotNone(children[0].poll(), 'Cancellation left the owned child running')
            self.assertTrue(children[0].stdout.closed)
            self.assertTrue(children[0].stderr.closed)
        finally:
            for child, communicate in zip(children, original_communicate):
                if child.poll() is None:
                    child.kill()
                if not child.stdout.closed or not child.stderr.closed:
                    communicate(timeout=5)
                child.wait(timeout=5)
                child.stdout.close(); child.stderr.close()

    def test_tampered_envelope_schema_and_nonfinite_inputs_rejected(self):
        api = self.module(); item = request('health', {}); item['input_hash'] = '0'*64
        with self.assertRaises(ValueError): api.execute(item)
        for item in [dict(request('health', {}), extra=1), dict(request('health', {}), as_of='2024-01-01'),
                     request('normalize', {'records': [], 'unexpected': True})]:
            with self.assertRaises(ValueError): api.execute(item)
        with self.assertRaises(ValueError): api.payload_hash({'value': float('nan')})
        with self.assertRaises(ValueError): api.payload_hash({'nested': [[[[1]]]]}, max_depth=2)

    def test_source_specific_original_json_csv_html_conversion_is_pending(self):
        for market in ['TWSE', 'TPEX']:
            for format in ['json', 'csv', 'html']:
                response = self.execute('normalize', {'records': [monthly_import(format, market)], 'mode': 'historical_replay'})
                self.assertEqual(response['status'], 'succeeded', response)
                normalized = response['result']['events'][0]
                self.assertEqual(normalized['period']['end'], '2024-04-30')
                self.assertEqual(normalized['facts'][0]['value'], 1200000)
                self.assertEqual(normalized['facts'][0]['original']['unit'], 'thousand_TWD')
                self.assertTrue(normalized['facts'][0]['numeric_verified'])
                self.assertFalse(normalized['facts'][0]['eligible_for_trading'])
                self.assertEqual(normalized['published']['precision'], 'unknown')
                self.assertEqual(normalized['sources'][0]['raw_sha256'], monthly_import(format, market)['raw_sha256'])

    def test_identity_mapping_cannot_rewrite_official_issuer_or_add_unknown_fields(self):
        for extra in [{'code': '7777', 'market': 'TPEX'}, {'market': 'TPEX'}, {'unexpected': 'value'}]:
            item = monthly_import(); item['context']['issuer_codes'] = ['9999']
            item['context']['issuers']['9999'].update(extra)
            response = self.execute('normalize', {'records': [item]})
            self.assertEqual(response['status'], 'blocked')
            self.assertEqual(response['result']['events'], [])

    def test_issuer_mapping_must_be_an_object(self):
        item = monthly_import(); item['context']['issuers'] = ['9999']
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(response['result']['events'], [])

    def test_disclosure_without_any_stable_document_identifier_is_blocked(self):
        item = monthly_import(); row = {'公司代號': '9999', '主旨': 'SYNTHETIC UNIDENTIFIED DOCUMENT'}
        item.update(source_id='mops_preliminary_results', text=json.dumps([row]), url='https://mops.twse.com.tw/mops/web/t05st01')
        item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        item['context'].update(market='TWSE', period=event()['period'], basis_period='ytd')
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(response['status'], 'blocked')
        self.assertIn('stable source serial', response['errors'][0]['message'])

    def test_preliminary_documents_have_stable_distinct_release_identities(self):
        item = monthly_import()
        rows = [{'公司代號': '9999', '主旨': 'SYNTHETIC RELEASE ONE', '發言日期': '113/05/14', '基本每股盈餘（元）': '-1.5'},
                {'公司代號': '9999', '主旨': 'SYNTHETIC RELEASE TWO', '發言日期': '113/05/15', '基本每股盈餘（元）': '-1.6'}]
        item.update(source_id='mops_preliminary_results', text=json.dumps(rows, ensure_ascii=False), url='https://mops.twse.com.tw/mops/web/t05st01')
        item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        item['context'].update(market='TWSE', period=event()['period'], basis_period='ytd')
        first = self.execute('normalize', {'records': [item]})
        self.assertEqual(first['status'], 'succeeded', first['errors'])
        self.assertEqual(len({e['event_id'] for e in first['result']['events']}), 2)
        ids = [e['event_id'] for e in first['result']['events']]
        rows[0]['基本每股盈餘（元）'] = '-1.7'; rows.reverse()
        item['text'] = json.dumps(rows, ensure_ascii=False); item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        item['first_seen_at'] = item['retrieved_at'] = '2024-05-20T00:00:00+08:00'
        refreshed = self.execute('normalize', {'records': [item]})
        self.assertEqual(sorted(ids), sorted(e['event_id'] for e in refreshed['result']['events']))

    def test_ambiguous_preliminary_document_collisions_are_explicitly_blocked(self):
        item = monthly_import(); rows = [
            {'公司代號': '9999', '主旨': title, '發言日期': '113/05/15', '基本每股盈餘（元）': value}
            for title, value in [('SYNTHETIC ONE', '-1.5'), ('SYNTHETIC TWO', '-1.6')]]
        item.update(source_id='mops_preliminary_results', text=json.dumps(rows), url='https://mops.twse.com.tw/mops/web/t05st01')
        item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        item['context'].update(market='TWSE', period=event()['period'], basis_period='ytd')
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(response['status'], 'blocked')
        self.assertTrue(any('collision' in row['message'].lower() for row in response['errors']))
        self.assertEqual(response['result']['events'], [])
        for index, row in enumerate(rows): row['公告序號'] = str(index+1)
        item['text'] = json.dumps(rows); item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(response['status'], 'succeeded', response['errors'])
        self.assertEqual(len({e['event_id'] for e in response['result']['events']}), 2)

    def test_separate_import_collisions_quarantine_every_candidate_and_keep_partial_coverage(self):
        records = [preliminary_import(), preliminary_import('SYNTHETIC TWO', '-1.4'), preliminary_import(), monthly_import()]
        response = self.execute('normalize', {'records': records})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual([e['kind'] for e in response['result']['events']], ['monthly_revenue'])
        self.assertEqual(len(response['result']['sources']), 3)
        failures = response['result']['rejected']
        self.assertEqual({row['index'] for row in failures}, {0, 1, 2})
        self.assertTrue(all(row['source_id'] == 'mops_preliminary_results' for row in failures))
        self.assertTrue(all('Source row 0:' in row['message'] and 'collision' in row['message'].lower() for row in failures))
        coverage = response['result']['coverage']
        self.assertEqual([row['event_count'] for row in coverage], [0, 0, 0, 1])
        self.assertEqual([row['status'] for row in coverage], ['failed', 'failed', 'failed', 'succeeded'])
        self.assertTrue(all(any('collision' in gap.lower() for gap in row['gaps']) for row in coverage[:3]))

    def test_changed_numeric_claim_with_unchanged_title_is_an_identity_collision(self):
        response = self.execute('normalize', {'records': [preliminary_import(), preliminary_import(value='-1.4')]})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(response['result']['events'], [])
        self.assertEqual(len(response['result']['rejected']), 2)

    def test_canonical_import_mix_checks_document_identity_even_with_changed_event_id(self):
        first = self.execute('normalize', {'records': [preliminary_import()]})['result']
        canonical = first['events'][0]; canonical['event_id'] = 'synthetic-alternate-canonical-id'
        response = self.execute('normalize', {'records': [canonical, preliminary_import('SYNTHETIC TWO', '-1.4')],
                                              'sources': first['sources']})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(response['result']['events'], [])
        self.assertEqual({row['index'] for row in response['result']['rejected']}, {0, 1})
        self.assertEqual(len(response['result']['sources']), 2)
        self.assertTrue(all(row['event_count'] == 0 and row['status'] == 'failed' for row in response['result']['coverage']))

    def test_duplicate_disclosures_and_snapshot_metadata_refreshes_are_idempotent(self):
        first = preliminary_import(); refreshed = deepcopy(first)
        row = json.loads(refreshed['text'])[0]; row['備註'] = 'SYNTHETIC unrelated snapshot metadata'
        refreshed['text'] = json.dumps([row], ensure_ascii=False)
        refreshed['raw_sha256'] = hashlib.sha256(refreshed['text'].encode()).hexdigest()
        refreshed['retrieved_at'] = '2024-05-18T09:00:00+08:00'
        response = self.execute('normalize', {'records': [first, deepcopy(first), refreshed]})
        self.assertEqual(response['status'], 'succeeded', response['errors'])
        self.assertEqual(len(response['result']['events']), 1)
        self.assertEqual(len(response['result']['sources']), 2)
        self.assertEqual([row['event_count'] for row in response['result']['coverage']], [1, 0, 0])
        duplicate = deepcopy(first); duplicate['text'] = json.dumps(json.loads(first['text'])*2, ensure_ascii=False)
        duplicate['raw_sha256'] = hashlib.sha256(duplicate['text'].encode()).hexdigest()
        response = self.execute('normalize', {'records': [duplicate]})
        self.assertEqual(response['status'], 'succeeded', response['errors'])
        self.assertEqual(len(response['result']['events']), 1)
        replay = self.execute('normalize', {'records': response['result']['events'], 'sources': response['result']['sources']})
        self.assertEqual(replay['result']['events'], response['result']['events'])
        earlier = request('normalize', {'records': [preliminary_import()]})
        earlier['as_of'] = '2024-05-01T00:00:00+08:00'
        old = self.module().execute(earlier)['result']
        combined = self.execute('normalize', {'records': old['events']+response['result']['events'],
                                              'sources': old['sources']+response['result']['sources']})
        self.assertEqual(combined['status'], 'succeeded', combined['errors'])
        self.assertEqual(len(combined['result']['events']), 1)

    def test_genuine_serials_remain_distinct_across_imports(self):
        response = self.execute('normalize', {'records': [preliminary_import(公告序號='1'),
                                                         preliminary_import('SYNTHETIC TWO', '-1.4', 公告序號='2')]})
        self.assertEqual(response['status'], 'succeeded', response['errors'])
        self.assertEqual(len(response['result']['events']), 2)

    def test_sync_reconciles_conflicting_document_identities_across_sources(self):
        api = self.module(); sources = importlib.import_module('core.financial_sources'); imports = {}
        for industry, value in [('ci', '-1.5'), ('basi', '-1.4')]:
            item = monthly_import(); item.update(source_id='twse_income_statement_'+industry,
                                                url='https://openapi.twse.com.tw/v1/opendata/t187ap06_L_'+industry)
            item['text'] = json.dumps([{'公司代號': '9999', '年度': '113', '季別': '1', '基本每股盈餘（元）': value}])
            item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
            imports[item['source_id']] = item
        context = monthly_import()['context']; context['basis_period'] = 'ytd'
        with patch.object(sources, 'fetch_official', side_effect=lambda source_id, **kwargs: deepcopy(imports[source_id])):
            response = api.execute(request('sync', {'source_ids': list(imports), 'context': context}))
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(response['result']['events'], [])
        self.assertEqual({row['source_id'] for row in response['result']['rejected']}, set(imports))
        self.assertEqual([row['event_count'] for row in response['result']['coverage']], [0, 0])
        self.assertEqual(len(response['result']['sources']), 2)

    def test_pdf_reference_metadata_survives_api_and_replay_without_fetching(self):
        item = event('annual_report'); source = item['sources'][0]
        source.update(media_type='application/pdf', raw_text=None, artifact_pointer='opaque:synthetic-annual-pdf',
                      url='https://ir.example.com/synthetic-annual.pdf')
        item['published']['locator'] = {'page': '1', 'field': 'publication'}
        item['facts'][0]['proof']['locator'] = {'page': '7', 'field': 'basic EPS'}
        with patch('requests.get', side_effect=AssertionError('Reference URLs must never be fetched')):
            response = self.execute('normalize', {'records': [item], 'sources': [source]})
            self.assertEqual(response['status'], 'succeeded', response['errors'])
            normalized = response['result']['events'][0]
            self.assertEqual(normalized['sources'][0]['artifact_pointer'], source['artifact_pointer'])
            self.assertEqual(normalized['sources'][0]['raw_sha256'], source['raw_sha256'])
            self.assertEqual(normalized['published']['locator']['page'], '1')
            self.assertFalse(normalized['published']['verified'])
            self.assertFalse(normalized['facts'][0]['proof']['verified'])
            self.assertFalse(normalized['facts'][0]['numeric_verified'])
            self.assertFalse(normalized['facts'][0]['eligible_for_trading'])
            self.assertEqual(normalized['availability']['status'], 'pending')
            replay = self.execute('normalize', {'records': response['result']['events'], 'sources': response['result']['sources']})
            self.assertEqual(replay['result']['events'], response['result']['events'])

    def test_dns_phases_have_killable_fetch_deadlines_and_no_lingering_cli(self):
        import os
        import tempfile
        import time
        self.module(); sources = importlib.import_module('core.financial_sources')
        for stalled_call in [1, 2]:
            with tempfile.TemporaryDirectory(dir=ROOT/'artifacts') as directory:
                path = Path(directory)
                marker = path/'dns-entered.txt'
                hook = ('import socket,time,pathlib\n'
                        '_calls=0\n'
                        'def blocked_dns(*args,**kwargs):\n'
                        ' global _calls\n'
                        ' _calls+=1\n'
                        f' if _calls>={stalled_call}:\n'
                        f'  pathlib.Path({str(marker)!r}).write_text("DNS entered")\n'
                        '  time.sleep(60)\n'
                        ' return [(socket.AF_INET,socket.SOCK_STREAM,6,"",("1.1.1.1",443))]\n'
                        'socket.getaddrinfo=blocked_dns\n')
                (path/'sitecustomize.py').write_text(hook, encoding='utf-8')
                runner = ('import sys,time\nfrom core.financial_sources import fetch_official\n'
                          'start=time.monotonic()\n'
                          'try: fetch_official("twse_monthly_revenue",timeout=2)\n'
                          'except ValueError as error:\n'
                          ' print(str(error));sys.exit(0 if "timed out" in str(error).lower() else 3)\n'
                          'sys.exit(4)\n')
                env = dict(os.environ, PYTHONPATH=directory+os.pathsep+os.environ.get('PYTHONPATH', ''))
                start = time.monotonic()
                completed = subprocess.run([sys.executable, '-c', runner], cwd=ROOT, env=env,
                                           capture_output=True, text=True, timeout=7)
                self.assertEqual(completed.returncode, 0, completed.stderr+completed.stdout)
                self.assertTrue(marker.exists(), 'The stalled DNS phase must actually be entered')
                self.assertLess(time.monotonic()-start, 6)

    def test_aggregate_sync_deadline_retains_completed_source_and_skips_remaining(self):
        import time
        api = self.module(); sources = importlib.import_module('core.financial_sources'); calls = []
        def fetch(source_id, **kwargs):
            calls.append(source_id)
            if len(calls) == 2:
                time.sleep(.25)
                raise sources.SourceTimeoutError('Source timed out')
            return monthly_import()
        with patch.object(api, 'SYNC_WORK_SECONDS', .2), patch.object(sources, 'fetch_official', side_effect=fetch):
            response = self.execute('sync', {'source_ids': ['twse_monthly_revenue', 'tpex_monthly_revenue', 'twse_income_statement_ci'],
                                             'context': monthly_import()['context']})
        self.assertEqual(calls, ['twse_monthly_revenue', 'tpex_monthly_revenue'])
        self.assertEqual(len(response['result']['sources']), 1)
        self.assertEqual(len(response['result']['events']), 1)
        self.assertEqual(len(response['result']['coverage']), 3)
        self.assertTrue(any('timed out' in (row['error'] or '').lower() for row in response['result']['coverage'][1:]))

    def test_shared_evidence_registry_is_bounded_and_supports_replay(self):
        item = monthly_import(); rows = json.loads(item['text'])
        rows[0]['備註'] = 'SYNTHETIC ' * 400
        rows = [dict(rows[0], 公司代號=str(10000+i)) for i in range(40)]
        item['context']['issuers'] = {row['公司代號']: {'identity': 'SYNTHETIC-'+row['公司代號']} for row in rows}
        item['text'] = json.dumps(rows, ensure_ascii=False)
        item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(len(response['result']['events']), 40)
        self.assertEqual(len(response['result']['sources']), 1)
        self.assertLess(len(json.dumps(response)), len(item['text']) * 4)
        self.assertTrue(all(x['sources'][0]['raw_text'] is None for x in response['result']['events']))
        replay = self.execute('normalize', {'records': response['result']['events'], 'sources': response['result']['sources']})
        self.assertEqual(replay['result']['events'], response['result']['events'])
        self.assertEqual(replay['result']['sources'], response['result']['sources'])

    def test_snapshot_refresh_keeps_stable_business_event_identity(self):
        item = monthly_import(); first = self.execute('normalize', {'records': [item]})['result']['events'][0]
        rows = json.loads(item['text']); rows[0]['出表日期'] = '1130518'
        item['text'] = json.dumps(rows, ensure_ascii=False)
        item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        item['first_seen_at'] = item['retrieved_at'] = '2024-05-18T09:00:00+08:00'
        second = self.execute('normalize', {'records': [item]})['result']['events'][0]
        self.assertEqual(first['event_id'], second['event_id'])
        self.assertNotEqual(first['sources'][0]['raw_sha256'], second['sources'][0]['raw_sha256'])

    def test_accounting_standard_is_explicit_or_unknown_and_preserved(self):
        for standard in [None, 'TW_IFRS', 'IFRS']:
            item = event()
            if standard: item['facts'][0]['basis']['accounting_standard'] = standard
            response = self.execute('normalize', {'records': [item]})
            self.assertEqual(response['result']['events'][0]['facts'][0]['basis']['accounting_standard'], standard or 'unknown')

    def test_decimal_scale_conversion_is_exact_for_reported_fraction(self):
        item = monthly_import(); row = json.loads(item['text'])[0]; row['營業收入-當月營收'] = '1.13'
        item['text'] = json.dumps([row], ensure_ascii=False)
        item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(response['status'], 'succeeded', response)
        self.assertEqual(response['result']['events'][0]['facts'][0]['value'], 1130)

    def test_malformed_empty_partial_and_tampered_source_imports_are_blocked(self):
        for text in ['[]', '<html>Access denied</html>', '[{}]', '[{"公司代號":"9999"}]']:
            item = monthly_import(); item['text'] = text; item['raw_sha256'] = hashlib.sha256(text.encode()).hexdigest()
            response = self.execute('normalize', {'records': [item]})
            self.assertEqual(response['status'], 'blocked')
            self.assertEqual(response['result']['coverage'][0]['status'], 'failed')
        item = monthly_import(); item['raw_sha256'] = '0'*64
        self.assertEqual(self.execute('normalize', {'records': [item]})['status'], 'blocked')

    def test_statements_use_market_aliases_and_preserve_ytd_annual_basis(self):
        for market in ['TWSE', 'TPEX']:
            for quarter in ['1', '4']:
                item = monthly_import(market=market)
                row = ({'年度': '112', '季別': quarter, '公司代號': '9999'} if market == 'TWSE'
                       else {'Year': '112', 'Season': quarter, 'SecuritiesCompanyCode': '9999'})
                row.update({'基本每股盈餘（元）': '-1.5', '營業收入': '0'})
                item['text'] = json.dumps([row], ensure_ascii=False)
                item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
                item['source_id'] = market.lower()+'_income_statement_ci'
                item['url'] = ('https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci' if market == 'TWSE'
                               else 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci')
                item['context'].update(assurance='reviewed' if quarter == '1' else 'audited', basis_period='ytd')
                normalized = self.execute('normalize', {'records': [item]})['result']['events'][0]
                self.assertEqual(normalized['kind'], 'quarterly_report' if quarter == '1' else 'annual_report')
                eps = next(f for f in normalized['facts'] if f['metric'] == 'eps')
                self.assertEqual(eps['value'], -1.5); self.assertEqual(eps['basis']['eps'], 'basic')
                self.assertEqual(eps['basis']['period'], 'ytd')

    def test_mops_conference_and_preliminary_original_imports(self):
        for kind, source_id in [('investor_conference', 'mops_investor_conference'),
                                ('preliminary_results', 'mops_preliminary_results')]:
            for format in ['json', 'csv', 'html']:
                item = monthly_import(format)
                row = {'公司代號': '9999', '主旨': 'SYNTHETIC TEST ONLY', '發言日期': '113/05/15',
                       '召開法人說明會日期': '113/06/01', '基本每股盈餘（元）': '-1.5'}
                if format == 'json': text = json.dumps([row], ensure_ascii=False)
                elif format == 'csv': text = ','.join(row)+'\n'+','.join(row.values())+'\n'
                else: text = '<table><tr>'+''.join('<th>'+x+'</th>' for x in row)+'</tr><tr>'+''.join('<td>'+x+'</td>' for x in row.values())+'</tr></table>'
                item.update(source_id=source_id, text=text, raw_sha256=hashlib.sha256(text.encode()).hexdigest(),
                            url='https://mops.twse.com.tw/mops/web/t100sb07_1' if kind == 'investor_conference'
                            else 'https://mops.twse.com.tw/mops/web/t05st01')
                item['context'].update(market='TPEX', period={'start': '2024-01-01', 'end': '2024-03-31', 'label': '2024Q1'},
                                       basis_period='ytd', nature='actual')
                response = self.execute('normalize', {'records': [item]})
                self.assertEqual(response['status'], 'succeeded', response)
                normalized = response['result']['events'][0]
                self.assertEqual(normalized['kind'], kind)
                self.assertEqual(normalized['published']['precision'], 'date')
                self.assertEqual(normalized['availability']['historical_at'], '2024-05-15T16:00:00+00:00')
                self.assertEqual(normalized['facts'][0]['basis']['assurance'], 'preliminary')
                if kind == 'investor_conference':
                    self.assertEqual(normalized['scheduled']['date'], '2024-06-01')

    def test_mops_free_text_announcement_stays_unverified_numeric(self):
        item = monthly_import(); row = {'公司代號': '9999', '主旨': 'SYNTHETIC PRELIMINARY', '公告序號': 'SYNTHETIC-DOC-1', '說明': 'Synthetic self-assessed EPS -1.5'}
        item.update(source_id='mops_preliminary_results', text=json.dumps([row]), url='https://mops.twse.com.tw/mops/web/t05st01')
        item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        item['context'].update(market='TWSE', period=event()['period'], basis_period='ytd', nature='actual')
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(response['status'], 'succeeded', response)
        self.assertEqual(response['result']['events'][0]['facts'], [])
        self.assertTrue(response['result']['coverage'][0]['gaps'])

    def test_sync_has_per_source_failures_and_unavailable_categories(self):
        self.module()
        sources = importlib.import_module('core.financial_sources')
        def fetch(source_id, **kwargs):
            if source_id == 'twse_monthly_revenue': return monthly_import()
            raise ValueError('synthetic unavailable source')
        with patch.object(sources, 'fetch_official', side_effect=fetch):
            response = self.execute('sync', {'source_ids': ['twse_monthly_revenue', 'tpex_monthly_revenue'],
                                             'context': monthly_import()['context']})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual([x['status'] for x in response['result']['coverage'][:2]], ['succeeded', 'failed'])
        self.assertFalse(any(x['status'] == 'unavailable' for x in response['result']['coverage']))
        self.assertEqual(len(response['result']['events']), 1)

    def test_selected_issuer_scope_excludes_unrequested_rows_and_reports_missing(self):
        item = monthly_import(); rows = json.loads(item['text']); other = dict(rows[0], 公司代號='8888')
        item['text'] = json.dumps(rows+[other], ensure_ascii=False)
        item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        item['context']['issuer_codes'] = ['9999']
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(response['status'], 'succeeded', response)
        coverage = response['result']['coverage'][0]
        self.assertEqual(coverage['scope'], 'selected_issuers')
        self.assertEqual(coverage['requested_codes'], ['9999'])
        self.assertEqual(coverage['missing_codes'], [])
        self.assertEqual(coverage['excluded_row_count'], 1)
        item['context']['issuer_codes'].append('7777')
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(response['result']['coverage'][0]['missing_codes'], ['7777'])

    def test_sync_selected_issuer_succeeds_and_only_requested_unavailable_category_blocks(self):
        self.module(); sources = importlib.import_module('core.financial_sources')
        context = monthly_import()['context']; context['issuer_codes'] = ['9999']
        with patch.object(sources, 'fetch_official', return_value=monthly_import()):
            response = self.execute('sync', {'source_ids': ['twse_monthly_revenue'], 'context': context})
        self.assertEqual(response['status'], 'succeeded', response)
        response = self.execute('sync', {'source_ids': ['twse_investor_conference'], 'context': context})
        self.assertEqual(response['status'], 'blocked')
        self.assertEqual(response['result']['coverage'][0]['status'], 'unavailable')

    def test_full_synthetic_exchange_snapshot_remains_bounded(self):
        item = monthly_import(); first = json.loads(item['text'])[0]
        rows = [dict(first, 公司代號=str(10000+i)) for i in range(1090)]
        item['text'] = json.dumps(rows, ensure_ascii=False)
        item['raw_sha256'] = hashlib.sha256(item['text'].encode()).hexdigest()
        item['context']['issuers'] = {row['公司代號']: {'identity': 'SYNTHETIC-'+row['公司代號']} for row in rows}
        response = self.execute('normalize', {'records': [item]})
        self.assertEqual(len(response['result']['events']), 1090)
        self.assertEqual(response['status'], 'succeeded', response['errors'][:1])
        self.assertLess(len(json.dumps(response, ensure_ascii=False).encode()), 24*1024*1024)

    def test_network_adapter_rejects_error_html_redirect_empty_and_oversized_responses(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        import socket
        self.module(); sources = importlib.import_module('core.financial_sources')
        cases = [(200, 'application/json', b'<html>Access denied</html>'),
                 (200, 'text/html', b'<html>Access denied</html>'),
                 (302, 'application/json', b'[]'), (200, 'application/json', b'[]'),
                 (200, 'application/json', b'x' * (4*1024*1024+1))]
        for status, media, content in cases:
            response = SimpleNamespace(status_code=status, headers={'Content-Type': media},
                                       iter_content=lambda chunk_size: iter([content]))
            with patch.object(sources.socket, 'getaddrinfo', return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.1.1.1', 443))]), \
                 patch.object(sources.requests, 'get', return_value=nullcontext(response)):
                with self.assertRaises(ValueError): sources._download_official('twse_monthly_revenue')

    def test_shared_registry_hash_tamper_is_rejected(self):
        response = self.execute('normalize', {'records': [event()]})
        response['result']['sources'][0]['raw_text'] += 'tampered'
        with self.assertRaises(ValueError):
            self.execute('normalize', {'records': response['result']['events'], 'sources': response['result']['sources']})

    def test_financial_cli_rejects_duplicate_json_fields(self):
        text = json.dumps(request('health', {})).replace('"payload": {}', '"payload": {"hidden": true}, "payload": {}')
        completed = subprocess.run([sys.executable, str(ROOT/'scripts/research_data_service.py'), '--stdio'],
                                   input=text, text=True, encoding='utf-8', capture_output=True, cwd=ROOT)
        self.assertEqual(completed.returncode, 2, completed.stdout)

    def test_urls_cannot_redirect_adapter_or_reference_to_private_host(self):
        for url in ['http://127.0.0.1/test', 'https://localhost/', 'file:///etc/passwd',
                    'https://openapi.twse.com.tw.evil.example/', 'https://user:pass@openapi.twse.com.tw/v1/opendata/t187ap05_L']:
            item = monthly_import(); item['url'] = url
            self.assertEqual(self.execute('normalize', {'records': [item]})['status'], 'blocked')
        with self.assertRaises(ValueError): self.execute('sync', {'source_ids': ['https://localhost/']})

    def test_real_cli_stdio_and_file_protocol_equal_api(self):
        import tempfile
        item = request('normalize', {'records': [event()], 'mode': 'historical_replay'})
        expected = self.module().execute(item)
        completed = subprocess.run([sys.executable, str(ROOT/'scripts/research_data_service.py'), '--stdio'],
                                   input=json.dumps(item), text=True, encoding='utf-8', capture_output=True, cwd=ROOT)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), expected)
        with tempfile.TemporaryDirectory(dir=ROOT/'artifacts') as temporary:
            path = Path(temporary); (path/'request.json').write_text(json.dumps(item), encoding='utf-8')
            completed = subprocess.run([sys.executable, str(ROOT/'scripts/research_data_service.py'), '--request', str(path/'request.json'),
                                        '--output', str(path/'result.json')], text=True, encoding='utf-8', capture_output=True, cwd=ROOT)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads((path/'result.json').read_text(encoding='utf-8')), expected)


if __name__ == '__main__': unittest.main()
