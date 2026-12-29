"""Synthetic evidence only; no real issuer facts are committed."""
from copy import deepcopy
import hashlib
import importlib
import json
import unittest


def event(kind='quarterly_report'):
    raw = json.dumps({'eps': '-1.50', 'publication': '2024-05-15T17:00:00+08:00'}, ensure_ascii=False)
    period = {'start': '2024-01-01', 'end': '2024-03-31', 'label': '2024Q1'}
    return {
        'event_id': 'synthetic-event-1', 'kind': kind,
        'issuer': {'market': 'TWSE', 'code': '9999', 'identity': 'SYNTHETIC-LEGAL-ENTITY-1'},
        'source_event_id': 'synthetic-document-1', 'period': period, 'status': 'released',
        'scheduled': None,
        'published': {'at': '2024-05-15T17:00:00+08:00', 'date': None, 'precision': 'timestamp',
                      'verified': True, 'source_id': 'document', 'locator': {'pointer': '/publication'}},
        'first_seen_at': '2024-05-16T09:00:00+08:00', 'retrieved_at': '2024-05-17T09:00:00+08:00',
        'legacy_available_at': None, 'title': 'SYNTHETIC TEST ONLY', 'industry': None,
        'revision': {'kind': 'original', 'supersedes': None},
        'facts': [{'metric': 'eps', 'value': -1.5, 'currency': 'TWD', 'unit': 'TWD/share',
                   'original': {'value': -1.5, 'currency': 'TWD', 'unit': 'TWD/share'}, 'period': period,
                   'basis': {'nature': 'actual', 'period': 'ytd', 'scope': 'consolidated',
                             'eps': 'basic', 'assurance': 'reviewed'},
                   'proof': {'source_id': 'document', 'locator': {'pointer': '/eps'},
                             'raw_value': '-1.50', 'verified': True}}],
        'sources': [{'source_id': 'document', 'url': 'https://mops.twse.com.tw/mops/web/t164sb04',
                     'raw_sha256': hashlib.sha256(raw.encode('utf-8')).hexdigest(),
                     'raw_text': raw, 'media_type': 'application/json',
                     'retrieved_at': '2024-05-17T09:00:00+08:00', 'artifact_pointer': None}],
    }


class FinancialEventTests(unittest.TestCase):
    def module(self):
        self.assertIsNotNone(importlib.util.find_spec('core.financial_events'), 'financial event normalization is missing')
        return importlib.import_module('core.financial_events')

    def normalize(self, item, mode='historical_replay', as_of='2024-06-01T00:00:00+08:00'):
        return self.module().normalize_event(item, mode=mode, as_of=as_of)

    def test_all_five_kinds_and_independent_publication_numeric_verification(self):
        for kind in ['monthly_revenue', 'quarterly_report', 'annual_report', 'investor_conference', 'preliminary_results']:
            item = event(kind)
            if kind == 'monthly_revenue':
                item['period'] = {'start': '2024-03-01', 'end': '2024-03-31', 'label': '2024-03'}
            if kind == 'annual_report':
                item['period'] = {'start': '2023-01-01', 'end': '2023-12-31', 'label': '2023'}
            normalized = self.normalize(item)
            self.assertEqual(normalized['kind'], kind)
            self.assertEqual(normalized['availability']['historical_at'], '2024-05-15T09:00:00+00:00')
            self.assertEqual(normalized['availability']['live_at'], '2024-05-16T01:00:00+00:00')
            self.assertTrue(normalized['facts'][0]['numeric_verified'])
            self.assertTrue(normalized['facts'][0]['eligible_for_trading'])

    def test_live_mode_and_floor_cannot_move_availability_backwards(self):
        item = event(); item['legacy_available_at'] = '2024-05-20T00:00:00+08:00'
        normalized = self.normalize(item, 'live')
        self.assertEqual(normalized['availability']['historical_at'], '2024-05-19T16:00:00+00:00')
        self.assertEqual(normalized['availability']['selected_at'], '2024-05-19T16:00:00+00:00')

    def test_date_only_publication_uses_next_taipei_day(self):
        item = event(); source = item['sources'][0]
        source['raw_text'] = source['raw_text'].replace('2024-05-15T17:00:00+08:00', '2024-05-15')
        source['raw_sha256'] = hashlib.sha256(source['raw_text'].encode()).hexdigest()
        item['published'].update(at=None, date='2024-05-15', precision='date')
        self.assertEqual(self.normalize(item)['availability']['historical_at'], '2024-05-15T16:00:00+00:00')

    def test_unknown_or_estimated_publication_never_enables_trading(self):
        for estimated in [False, True]:
            item = event()
            if estimated: item['published']['verified'] = False
            else: item['published'] = {'at': None, 'date': None, 'precision': 'unknown', 'verified': False, 'source_id': None, 'locator': None}
            normalized = self.normalize(item)
            self.assertEqual(normalized['availability']['status'], 'pending')
            self.assertIsNone(normalized['availability']['selected_at'])
            self.assertTrue(normalized['facts'][0]['numeric_verified'])
            self.assertFalse(normalized['facts'][0]['eligible_for_trading'])

    def test_missing_zero_negative_remain_distinct(self):
        for value, raw in [(None, ''), (0, '0'), (-1.5, '-1.50')]:
            item = event(); fact = item['facts'][0]; source = item['sources'][0]
            fact['value'] = value; fact['original']['value'] = value; fact['proof']['raw_value'] = raw
            source['raw_text'] = json.dumps({'eps': raw, 'publication': item['published']['at']})
            source['raw_sha256'] = hashlib.sha256(source['raw_text'].encode()).hexdigest()
            normalized = self.normalize(item)
            self.assertEqual(normalized['facts'][0]['value'], value)
            self.assertEqual(normalized['facts'][0]['numeric_verified'], value is not None)

    def test_hash_source_link_and_value_tamper_fail(self):
        mutations = [lambda i: i['sources'][0].update(raw_sha256='0'*64),
                     lambda i: i['facts'][0]['proof'].update(source_id='missing'),
                     lambda i: i['facts'][0].update(value=5),
                     lambda i: i['published'].update(at='2024-05-14T17:00:00+08:00')]
        for mutate in mutations:
            item = event(); mutate(item)
            with self.assertRaises(ValueError): self.normalize(item)

    def test_invalid_numbers_time_period_basis_and_units_are_rejected(self):
        mutations = [lambda i: i['facts'][0].update(value=True),
                     lambda i: i['facts'][0].update(value=float('nan')),
                     lambda i: i['facts'][0]['basis'].update(period='quarterly-ish'),
                     lambda i: i['facts'][0].update(unit='unknown'),
                     lambda i: i.update(retrieved_at='2024-05-17T09:00:00'),
                     lambda i: i['period'].update(end='2023-01-01'),
                     lambda i: i['facts'][0]['period'].update(end='2024-12-31')]
        for mutate in mutations:
            item = event(); mutate(item)
            with self.assertRaises(ValueError): self.normalize(item)

    def test_guidance_can_target_future_and_revisions_remain_distinct(self):
        item = event('investor_conference'); item['facts'][0]['basis']['nature'] = 'guidance'
        item['facts'][0]['period'] = {'start': '2024-07-01', 'end': '2024-09-30', 'label': '2024Q3'}
        for revision, status in [('amendment', 'released'), ('postponement', 'scheduled'), ('cancellation', 'cancelled')]:
            item['event_id'] = revision; item['revision'] = {'kind': revision, 'supersedes': 'earlier-event'}; item['status'] = status
            item['scheduled'] = {'date': '2024-07-01', 'at': None, 'certainty': 'estimated'}
            normalized = self.normalize(item)
            self.assertEqual(normalized['revision']['kind'], revision)
            self.assertEqual(normalized['status'], status)
            self.assertFalse(normalized['facts'][0]['eligible_for_trading'])

    def test_idempotent_normalization_and_missing_identity(self):
        first = self.normalize(event()); self.assertEqual(self.normalize(first), first)
        item = event(); del item['issuer']['identity']
        with self.assertRaises(ValueError): self.normalize(item)

    def test_imported_corporate_ir_reference_is_preserved_without_fetching(self):
        item = event(); item['sources'][0]['url'] = 'https://pr.tsmc.com/chinese/news/3131'
        self.assertEqual(self.normalize(item)['sources'][0]['url'], item['sources'][0]['url'])

    def test_pdf_metadata_reference_is_preserved_and_page_proofs_remain_unverified(self):
        item = event('annual_report'); source = item['sources'][0]
        source.update(media_type='application/pdf', raw_text=None, artifact_pointer='opaque:synthetic-pdf',
                      url='https://ir.example.com/synthetic-annual.pdf')
        item['published']['locator'] = {'page': '1', 'field': 'publication'}
        item['facts'][0]['proof']['locator'] = {'page': '7', 'field': 'basic EPS'}
        normalized = self.normalize(item)
        self.assertEqual(normalized['sources'][0], {**source, 'retrieved_at': '2024-05-17T01:00:00+00:00'})
        self.assertEqual(normalized['facts'][0]['proof']['locator'], {'page': '7', 'field': 'basic EPS'})
        self.assertFalse(normalized['published']['verified'])
        self.assertFalse(normalized['facts'][0]['proof']['verified'])
        self.assertFalse(normalized['facts'][0]['numeric_verified'])
        self.assertFalse(normalized['facts'][0]['eligible_for_trading'])
        self.assertEqual(normalized['availability']['status'], 'pending')
        self.assertIsNone(normalized['availability']['selected_at'])

    def test_pdf_text_is_rejected_in_embedded_and_shared_source_schemas(self):
        item = event(); item['sources'][0]['media_type'] = 'application/pdf'
        with self.assertRaises(ValueError): self.normalize(item)
        from tests.test_financial_research_api import request
        shared = deepcopy(item['sources'][0]); item['sources'][0]['raw_text'] = None
        with self.assertRaises(ValueError):
            self.module().validate_schema(request('normalize', {'records': [item], 'sources': [shared]}), 'request')
        result_source = self.module()._validator('result').schema['properties']['result']['properties']['sources']['items']
        from jsonschema import Draft202012Validator
        self.assertTrue(list(Draft202012Validator(result_source).iter_errors(shared)))

    def test_extraction_date_is_never_publication_proof(self):
        item = event(); source = item['sources'][0]
        source['raw_text'] = json.dumps({'eps': '-1.50', '出表日期': '2024-05-15'})
        source['raw_sha256'] = hashlib.sha256(source['raw_text'].encode()).hexdigest()
        item['published'].update(at=None, date='2024-05-15', precision='date', locator={'pointer': '/出表日期'})
        with self.assertRaises(ValueError): self.normalize(item)

    def test_full_publication_path_requires_explicit_publication_semantics(self):
        cases = [({'report_period': {'end': '2024-05-15'}}, '/report_period/end'),
                 ({'report_period_end': '2024-05-15'}, '/report_period_end'),
                 ({'report_period': {'published_date': '2024-05-15'}}, '/report_period/published_date'),
                 ({'extraction': {'publication': {'date': '2024-05-15'}}}, '/extraction/publication/date'),
                 ({'metadata': {'date': '2024-05-15'}}, '/metadata/date')]
        for raw, pointer in cases:
            with self.subTest(pointer=pointer):
                item = event(); raw['eps'] = '-1.50'; source = item['sources'][0]
                source['raw_text'] = json.dumps(raw, ensure_ascii=False)
                source['raw_sha256'] = hashlib.sha256(source['raw_text'].encode()).hexdigest()
                item['published'].update(at=None, date='2024-05-15', precision='date', locator={'pointer': pointer})
                with self.assertRaises(ValueError): self.normalize(item)

    def test_nested_explicit_publication_field_remains_verified(self):
        for pointer, raw in [('/document/publication/date', {'document': {'publication': {'date': '2024-05-15'}}}),
                             ('/report/published_date', {'report': {'published_date': '2024-05-15'}})]:
            item = event(); raw['eps'] = '-1.50'; source = item['sources'][0]
            source['raw_text'] = json.dumps(raw); source['raw_sha256'] = hashlib.sha256(source['raw_text'].encode()).hexdigest()
            item['published'].update(at=None, date='2024-05-15', precision='date', locator={'pointer': pointer})
            self.assertEqual(self.normalize(item)['availability']['status'], 'verified')

    def test_actual_future_period_cannot_be_hidden_by_unknown_publication(self):
        item = event(); item['published'] = {'at': None, 'date': None, 'precision': 'unknown', 'verified': False, 'source_id': None, 'locator': None}
        item['facts'][0]['period'] = {'start': '2025-01-01', 'end': '2025-03-31', 'label': '2025Q1'}
        with self.assertRaises(ValueError): self.normalize(item)

    def test_non_eps_metrics_cannot_claim_eps_basis(self):
        item = event(); item['facts'][0]['metric'] = 'revenue'
        with self.assertRaises(ValueError): self.normalize(item)


if __name__ == '__main__': unittest.main()
