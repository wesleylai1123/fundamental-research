"""Additive, bounded FinancialResearch V1 request/response contract."""
from __future__ import annotations

import hashlib
import time
from core.financial_events import normalize_event, payload_hash, timestamp, validate_schema
from core import financial_sources as sources

SYNC_WORK_SECONDS = 30.0


def _normalize(records, *, mode, as_of, source_registry=(), deadline=None):
    events = []; coverage = []; rejected = []; cache = {}
    registry = {}
    def register(source):
        if source['raw_text'] is not None:
            if hashlib.sha256(source['raw_text'].encode('utf-8')).hexdigest() != source['raw_sha256']:
                raise ValueError('Shared source raw hash mismatch')
            registry.setdefault(source['raw_sha256'], source)
    for source in source_registry: register(source)
    for index, record in enumerate(records):
        try:
            if 'kind' in record:
                for source in record.get('sources', []): register(source)
                events.append(normalize_event(record, mode=mode, as_of=as_of, source_registry=registry.values(), evidence_cache=cache))
            else:
                converted, source_coverage, failures, reference = sources.normalize_import(record, mode=mode, as_of=as_of, deadline=deadline)
                register(reference)
                events.extend(converted); coverage.append(source_coverage)
                for failure in failures:
                    # Keep source row in the readable message; index addresses the request record.
                    label = f'Source row {failure["index"]}: ' if 'index' in failure else ''
                    rejected.append({**failure, 'index': index, 'message': label+failure['message']})
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            failure = {'code': 'INVALID_RECORD', 'message': str(error)[:1000], 'index': index}
            if isinstance(record.get('source_id'), str):
                failure['source_id'] = record['source_id']
                coverage.append({'source_id': record['source_id'], 'status': 'failed', 'event_count': 0,
                                 'gaps': ['No complete source coverage established'], 'error': str(error)[:1000]})
            rejected.append(failure)
    if len(events) > 10000: raise ValueError('Normalized event count exceeds 10000')
    for event in events:
        for source in event['sources']:
            if source['raw_sha256'] in registry:
                source.update(raw_text=None, artifact_pointer='sha256:'+source['raw_sha256'])
    return events, coverage, rejected, list(registry.values())


def execute(request):
    started_at = time.monotonic()
    validate_schema(request, 'request')
    timestamp(request['as_of'])
    if payload_hash(request['payload']) != request['input_hash']:
        raise ValueError('Financial input hash mismatch')
    operation = request['operation']; payload = request['payload']; mode = payload.get('mode', 'historical_replay')
    events = []; coverage = []; rejected = []; errors = []; registry = []
    if operation == 'normalize':
        events, coverage, rejected, registry = _normalize(payload['records'], mode=mode, as_of=request['as_of'], source_registry=payload.get('sources', []))
        errors.extend(rejected)
    elif operation == 'sync':
        deadline = started_at + SYNC_WORK_SECONDS
        unavailable = {row['source_id']: row for row in sources.unavailable_coverage()}
        if any(key not in sources.SOURCES and key not in unavailable for key in payload['source_ids']):
            raise ValueError('Sync only accepts registered fixed official source IDs')
        for source_id in payload['source_ids']:
            if source_id in unavailable:
                coverage.append(unavailable[source_id])
                continue
            try:
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise sources.SourceTimeoutError('Aggregate sync work timed out; source was not started')
                imported = sources.fetch_official(source_id, timeout=min(sources.FETCH_TIMEOUT_SECONDS, remaining))
                imported['context'] = payload.get('context', {})
                imported_events, imported_coverage, imported_rejected, imported_sources = _normalize([imported], mode=mode, as_of=request['as_of'], deadline=deadline)
                events.extend(imported_events); coverage.extend(imported_coverage); rejected.extend(imported_rejected)
                registry.extend(imported_sources)
                errors.extend(imported_rejected)
            except (ValueError, OSError, TypeError, KeyError) as error:
                errors.append({'code': 'SOURCE_TIMEOUT' if isinstance(error, sources.SourceTimeoutError) else 'SOURCE_FETCH_FAILED',
                               'source_id': source_id, 'message': str(error)[:1000]})
                coverage.append({'source_id': source_id, 'status': 'failed', 'event_count': 0,
                                 'gaps': ['Source fetch failed; no coverage established'], 'error': str(error)[:1000]})
    response = {'contract': 'FinancialResearchResultV1', 'schema_version': '1.0.0',
                **{key: request[key] for key in ('request_id', 'operation', 'input_hash', 'as_of')},
                'status': 'blocked' if errors or any(row['status'] != 'succeeded' for row in coverage) else 'succeeded',
                'result': {'events': events, 'sources': registry, 'coverage': coverage, 'rejected': rejected, 'capabilities': sources.capabilities()},
                'errors': errors}
    response['result_hash'] = payload_hash(response)
    validate_schema(response, 'result')
    return response
