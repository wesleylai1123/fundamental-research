"""Additive, bounded FinancialResearch V1 request/response contract."""
from __future__ import annotations

import hashlib
import time
from core.financial_events import normalize_event, payload_hash, reconcile_event_indices, timestamp, validate_schema
from core import financial_sources as sources

SYNC_WORK_SECONDS = 30.0


def _normalize(records, *, mode, as_of, source_registry=(), deadline=None, origins=None, index_offset=0):
    events = []; coverage = []; rejected = []; cache = {}
    origins = origins if origins is not None else []
    registry = {}
    def register(source):
        # Rejected events may still contribute valid raw evidence, but malformed
        # metadata must never leak into the shared result registry.
        validate_schema(source, 'source')
        if source['raw_text'] is not None:
            if hashlib.sha256(source['raw_text'].encode('utf-8')).hexdigest() != source['raw_sha256']:
                raise ValueError('Shared source raw hash mismatch')
            if registry.get(source['raw_sha256'], {}).get('raw_text') is None:
                registry[source['raw_sha256']] = source
        elif source['media_type'] == 'application/pdf':
            registry.setdefault(source['raw_sha256'], source)
    for source in source_registry: register(source)
    for index, record in enumerate(records):
        index += index_offset
        try:
            if 'kind' in record:
                for source in record.get('sources', []): register(source)
                events.append(normalize_event(record, mode=mode, as_of=as_of, source_registry=registry.values(), evidence_cache=cache))
                origins.append({'index': index, 'source_id': record['sources'][0]['source_id'], 'row': None, 'coverage': None})
            else:
                row_indices = []
                converted, source_coverage, failures, reference = sources.normalize_import(
                    record, mode=mode, as_of=as_of, deadline=deadline, reconcile=False, row_indices=row_indices)
                register(reference)
                events.extend(converted); coverage.append(source_coverage)
                origins.extend({'index': index, 'source_id': record['source_id'], 'row': row, 'coverage': source_coverage}
                               for row in row_indices)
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
            if (source['media_type'] != 'application/pdf'
                    and registry.get(source['raw_sha256'], {}).get('raw_text') is not None):
                source.update(raw_text=None, artifact_pointer='sha256:'+source['raw_sha256'])
    return events, coverage, rejected, list(registry.values())


def _reconcile(events, origins, coverage):
    kept, conflicting = reconcile_event_indices(events)
    for row in coverage:
        row['event_count'] = 0
    for index in kept:
        row = origins[index]['coverage']
        if row is not None:
            row['event_count'] += 1
    rejected = []
    collision_gap = 'Document identity collision; all conflicting candidates quarantined and coverage is partial'
    for index in conflicting:
        origin = origins[index]
        prefix = f'Source row {origin["row"]}: ' if origin['row'] is not None else ''
        rejected.append({'code': 'DOCUMENT_ID_COLLISION', 'index': origin['index'], 'source_id': origin['source_id'],
                         'message': prefix+'Unresolved document identity collision; all conflicting candidates quarantined; supply an official serial/time identifier'})
        row = origin['coverage']
        if row is None:
            row = {'source_id': origin['source_id'], 'status': 'failed', 'event_count': 0, 'gaps': [], 'error': None}
            coverage.append(row)
            origin['coverage'] = row
        row.update(status='failed', error='Ambiguous document identity; partial source coverage retained')
        if collision_gap not in row['gaps']:
            row['gaps'].append(collision_gap)
    dropped_duplicates = set(range(len(events))) - set(kept) - set(conflicting)
    for index in dropped_duplicates:
        row = origins[index]['coverage']
        gap = 'Duplicate document candidates retained once; event_count counts retained unique events'
        if row is not None and gap not in row['gaps']:
            row['gaps'].append(gap)
    return [events[index] for index in kept], rejected


def execute(request):
    started_at = time.monotonic()
    validate_schema(request, 'request')
    timestamp(request['as_of'])
    if payload_hash(request['payload']) != request['input_hash']:
        raise ValueError('Financial input hash mismatch')
    operation = request['operation']; payload = request['payload']; mode = payload.get('mode', 'historical_replay')
    events = []; coverage = []; rejected = []; errors = []; registry = []; origins = []
    if operation == 'normalize':
        events, coverage, rejected, registry = _normalize(payload['records'], mode=mode, as_of=request['as_of'], source_registry=payload.get('sources', []), origins=origins)
        errors.extend(rejected)
    elif operation == 'sync':
        deadline = started_at + SYNC_WORK_SECONDS
        unavailable = {row['source_id']: row for row in sources.unavailable_coverage()}
        if any(key not in sources.SOURCES and key not in unavailable for key in payload['source_ids']):
            raise ValueError('Sync only accepts registered fixed official source IDs')
        for index, source_id in enumerate(payload['source_ids']):
            if source_id in unavailable:
                coverage.append(unavailable[source_id])
                continue
            try:
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise sources.SourceTimeoutError('Aggregate sync work timed out; source was not started')
                imported = sources.fetch_official(source_id, timeout=min(sources.FETCH_TIMEOUT_SECONDS, remaining))
                imported['context'] = payload.get('context', {})
                imported_events, imported_coverage, imported_rejected, imported_sources = _normalize(
                    [imported], mode=mode, as_of=request['as_of'], deadline=deadline, origins=origins, index_offset=index)
                events.extend(imported_events); coverage.extend(imported_coverage); rejected.extend(imported_rejected)
                registry.extend(imported_sources)
                errors.extend(imported_rejected)
            except (ValueError, OSError, TypeError, KeyError) as error:
                errors.append({'code': 'SOURCE_TIMEOUT' if isinstance(error, sources.SourceTimeoutError) else 'SOURCE_FETCH_FAILED',
                               'source_id': source_id, 'message': str(error)[:1000]})
                coverage.append({'source_id': source_id, 'status': 'failed', 'event_count': 0,
                                 'gaps': ['Source fetch failed; no coverage established'], 'error': str(error)[:1000]})
    events, collisions = _reconcile(events, origins, coverage)
    rejected.extend(collisions); errors.extend(collisions)
    registry = list({source['raw_sha256']: source for source in registry}.values())
    response = {'contract': 'FinancialResearchResultV1', 'schema_version': '1.0.0',
                **{key: request[key] for key in ('request_id', 'operation', 'input_hash', 'as_of')},
                'status': 'blocked' if errors or any(row['status'] != 'succeeded' for row in coverage) else 'succeeded',
                'result': {'events': events, 'sources': registry, 'coverage': coverage, 'rejected': rejected, 'capabilities': sources.capabilities()},
                'errors': errors}
    response['result_hash'] = payload_hash(response)
    validate_schema(response, 'result')
    return response
