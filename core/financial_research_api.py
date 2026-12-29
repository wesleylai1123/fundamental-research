"""Additive, bounded FinancialResearch V1 request/response contract."""
from __future__ import annotations

import time
from core.financial_events import (MAX_SOURCES, normalize_event, payload_hash, reconcile_event_indices,
                                   timestamp, validate_schema, validate_source)
from core import financial_sources as sources

SYNC_WORK_SECONDS = 30.0


class SourceCapacityError(ValueError):
    """A record would exceed the request-wide distinct source budget."""


def _normalize(records, *, mode, as_of, source_registry=(), deadline=None, origins=None, index_offset=0, registry=None):
    events = []; coverage = []; rejected = []; cache = {}
    origins = origins if origins is not None else []
    registry = registry if registry is not None else {}
    def register(source):
        # Rejected events may still contribute valid raw evidence, but malformed
        # metadata must never leak into the shared result registry.
        validate_source(source, evidence_cache=cache)
        key = source['raw_sha256']
        if key not in registry and len(registry) >= MAX_SOURCES:
            raise SourceCapacityError(f'Aggregate source capacity of {MAX_SOURCES} distinct hashes exceeded at {key}; record not ingested')
        if key not in registry or (registry[key]['raw_text'] is None and source['raw_text'] is not None):
            registry[key] = source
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
            capacity = isinstance(error, SourceCapacityError)
            failure = {'code': 'SOURCE_CAPACITY_EXCEEDED' if capacity else 'INVALID_RECORD', 'message': str(error)[:1000], 'index': index}
            source_id = record.get('source_id')
            if capacity and not isinstance(source_id, str):
                source_id = record['sources'][0]['source_id']
            if isinstance(source_id, str):
                failure['source_id'] = source_id
                coverage.append({'source_id': source_id, 'status': 'failed', 'event_count': 0,
                                 'gaps': ['Aggregate source capacity exceeded; record not ingested and coverage is partial'
                                          if capacity else 'No complete source coverage established'], 'error': str(error)[:1000]})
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
    events = []; coverage = []; rejected = []; errors = []; origins = []; shared_registry = {}
    if operation == 'normalize':
        events, coverage, rejected, _ = _normalize(payload['records'], mode=mode, as_of=request['as_of'], source_registry=payload.get('sources', []), origins=origins, registry=shared_registry)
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
                imported_events, imported_coverage, imported_rejected, _ = _normalize(
                    [imported], mode=mode, as_of=request['as_of'], deadline=deadline, origins=origins, index_offset=index, registry=shared_registry)
                events.extend(imported_events); coverage.extend(imported_coverage); rejected.extend(imported_rejected)
                errors.extend(imported_rejected)
            except (ValueError, OSError, TypeError, KeyError) as error:
                errors.append({'code': 'SOURCE_TIMEOUT' if isinstance(error, sources.SourceTimeoutError) else 'SOURCE_FETCH_FAILED',
                               'source_id': source_id, 'message': str(error)[:1000]})
                coverage.append({'source_id': source_id, 'status': 'failed', 'event_count': 0,
                                 'gaps': ['Source fetch failed; no coverage established'], 'error': str(error)[:1000]})
    events, collisions = _reconcile(events, origins, coverage)
    rejected.extend(collisions); errors.extend(collisions)
    registry = list(shared_registry.values())
    response = {'contract': 'FinancialResearchResultV1', 'schema_version': '1.0.0',
                **{key: request[key] for key in ('request_id', 'operation', 'input_hash', 'as_of')},
                'status': 'blocked' if errors or any(row['status'] != 'succeeded' for row in coverage) else 'succeeded',
                'result': {'events': events, 'sources': registry, 'coverage': coverage, 'rejected': rejected, 'capabilities': sources.capabilities()},
                'errors': errors}
    response['result_hash'] = payload_hash(response)
    validate_schema(response, 'result')
    return response
