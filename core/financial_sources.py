"""Fixed official TWSE/TPEX snapshots and evidence-preserving original imports.

Swagger metadata was checked against official endpoints; no client URL is fetched.
Snapshots do not prove publication times or historical complete coverage.
"""
from __future__ import annotations

import calendar
from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import ipaddress
import json
import os
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit
import requests

from core.financial_events import (KINDS, MAX_SOURCE_BYTES, ROOT, SCALES, normalize_event, number,
                                   official_url, payload_hash, reconcile_event_indices, source_date, source_rows, strict_json, timestamp)

FETCH_TIMEOUT_SECONDS = 20.0


class SourceTimeoutError(ValueError):
    """A source did not finish within the caller's remaining work budget."""

MEDIA = {'json': 'application/json', 'csv': 'text/csv', 'html': 'text/html'}
METADATA = {'TWSE': 'https://openapi.twse.com.tw/v1/swagger.json',
            'TPEX': 'https://www.tpex.org.tw/openapi/swagger.json'}
SOURCES = {}
for _market, _base, _monthly, _statement in [
        ('TWSE', 'https://openapi.twse.com.tw/v1/opendata/', 't187ap05_L', 't187ap06_L_'),
        ('TPEX', 'https://www.tpex.org.tw/openapi/v1/', 'mopsfin_t187ap05_O', 'mopsfin_t187ap06_O_')]:
    SOURCES[_market.lower()+'_monthly_revenue'] = {'market': _market, 'category': 'monthly_revenue',
                                                   'url': _base+_monthly, 'metadata_url': METADATA[_market]}
    for _industry in ('ci', 'basi', 'bd', 'fh', 'ins', 'mim'):
        SOURCES[_market.lower()+'_income_statement_'+_industry] = {
            'market': _market, 'category': 'income_statement', 'url': _base+_statement+_industry,
            'metadata_url': METADATA[_market]}
IMPORT_SOURCES = {
    'mops_investor_conference': {'category': 'investor_conference', 'url': 'https://mops.twse.com.tw/mops/web/t100sb07_1'},
    'mops_preliminary_results': {'category': 'preliminary_results', 'url': 'https://mops.twse.com.tw/mops/web/t05st01'},
}


def capabilities():
    return {'operations': ['health', 'normalize', 'sync'], 'event_kinds': list(KINDS),
            'markets': ['TWSE', 'TPEX'], 'models': False,
            'bulk_sources': [{'source_id': key, **value} for key, value in SOURCES.items()],
            'import_sources': [{'source_id': key, **value} for key, value in IMPORT_SOURCES.items()],
            'unavailable_sources': unavailable_coverage(),
            'historical_publication_required': True}


def fetch_official(source_id, *, timeout=FETCH_TIMEOUT_SECONDS):
    """Killable boundary bounds every DNS, retry, download and parse phase."""
    if source_id not in SOURCES:
        raise ValueError('Unknown fixed official source')
    if not isinstance(timeout, (float, int)) or not 0 < timeout <= FETCH_TIMEOUT_SECONDS:
        raise SourceTimeoutError('Official source timed out before fetch could start')
    deadline = time.monotonic() + timeout
    process = subprocess.Popen([sys.executable, '-m', 'core.financial_sources', '--fetch-worker', source_id],
                               cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    completed = False
    try:
        content, errors = process.communicate(timeout=max(0, deadline-time.monotonic()))
        completed = True
    except subprocess.TimeoutExpired as error:
        raise SourceTimeoutError('Official source timed out (including DNS and retries)') from error
    finally:
        # This owned worker creates no descendants. Reap it and close its pipes
        # on every exit, including KeyboardInterrupt and transport failures.
        try:
            if not completed:
                if process.poll() is None:
                    process.kill()
                try:
                    # communicate also joins Windows pipe-reader threads before
                    # the streams are closed; wait alone leaves them racing.
                    process.communicate()
                finally:
                    process.wait()
        finally:
            for stream in (process.stdout, process.stderr):
                stream.close()
    if len(content) > 2*MAX_SOURCE_BYTES + 65536:
        raise ValueError('Official worker output exceeds bounded response size')
    if process.returncode:
        message = errors.decode('utf-8', errors='replace').strip()[:1000]
        raise ValueError('Official source fetch failed: '+message)
    result = strict_json(content.decode('utf-8'))
    if not isinstance(result, dict) or result.get('source_id') != source_id:
        raise ValueError('Invalid official source worker response')
    return result


def _download_official(source_id):
    """Worker-only fixed URL transport; its parent enforces the absolute deadline."""
    if source_id not in SOURCES:
        raise ValueError('Unknown fixed official source')
    url = SOURCES[source_id]['url']; host = urlsplit(url).hostname
    official_url(url)
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError('Official host must resolve to public addresses')
    error = None
    for attempt in range(2):
        try:
            deadline = time.monotonic() + 15
            # requests uses its established CA bundle and keeps both certificate and
            # hostname validation enabled (including Windows/Python 3.14).
            with requests.get(url, headers={'Accept': 'application/json', 'User-Agent': 'FinancialResearch/1.0'},
                              timeout=(3, 8), stream=True, allow_redirects=False) as response:
                if response.status_code in (429, 500, 502, 503, 504):
                    response.raise_for_status()
                if response.status_code != 200 or response.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                    raise ValueError('Official source returned non-JSON or non-success response')
                chunks = []; size = 0
                for chunk in response.iter_content(chunk_size=65536):
                    if time.monotonic() > deadline: raise ValueError('Official response exceeded total time limit')
                    size += len(chunk)
                    if size > MAX_SOURCE_BYTES: raise ValueError('Official response exceeds 4 MiB')
                    chunks.append(chunk)
                content = b''.join(chunks)
                if not content or len(content) > MAX_SOURCE_BYTES:
                    raise ValueError('Official response is empty or exceeds 4 MiB')
                text = content.decode('utf-8')
                source_rows(text, 'application/json')
                now = datetime.now(timezone.utc).isoformat()
                return {'source_id': source_id, 'format': 'json', 'text': text,
                        'raw_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(), 'url': url,
                        'first_seen_at': now, 'retrieved_at': now, 'context': {}}
        except (requests.RequestException, TimeoutError, OSError) as exc:
            error = exc
    raise ValueError('Official source fetch failed: '+str(error)[:500])


def _field(row, *aliases, required=True):
    present = [key for key in aliases if key in row]
    if len(present) > 1 and len({str(row[key]) for key in present}) > 1:
        raise ValueError('Conflicting official field aliases')
    if not present:
        if required: raise ValueError('Official row missing field: '+aliases[0])
        return None, None
    return present[0], row[present[0]]


def _period(start, end, label):
    return {'start': start.isoformat(), 'end': end.isoformat(), 'label': label}


def _year(raw):
    text = str(raw).strip()
    if not text.isdigit(): raise ValueError('Invalid source year')
    value = int(text)
    return value + 1911 if value < 1911 else value


def _fact(metric, raw, field, row_index, period, context, *, eps='not_applicable', unit=None, basis_period=None):
    unit = unit or context.get('unit')
    if unit not in SCALES: raise ValueError('Explicit supported original unit required')
    original = number(raw); target, scale = SCALES[unit]
    currency = 'TWD' if target.startswith('TWD') else None
    if currency == 'TWD' and context.get('currency') != 'TWD':
        raise ValueError('Explicit original TWD currency required')
    value = original * scale if original is not None else None
    return {'metric': metric, 'value': float(value) if value is not None else None,
            'currency': currency, 'unit': target,
            'original': {'value': float(original) if original is not None else None, 'currency': currency, 'unit': unit},
            'period': deepcopy(period),
            'basis': {'nature': context.get('nature', 'actual'), 'period': basis_period or context.get('basis_period'),
                      'scope': context.get('scope'), 'eps': eps, 'assurance': context.get('assurance'),
                      'accounting_standard': context.get('accounting_standard', 'unknown')},
            'proof': {'source_id': 'original', 'locator': {'row': row_index, 'field': field},
                      'raw_value': raw, 'verified': True}}


def _convert(row, index, item, source, context, source_reference):
    _, code = _field(row, '公司代號', 'SecuritiesCompanyCode', '公司代碼')
    code = str(code).strip()
    identities = context.get('issuers', {})
    if not isinstance(identities, dict):
        raise ValueError('Issuer mappings must be an object keyed by official issuer code')
    issuer_identity = identities.get(code)
    if not isinstance(issuer_identity, dict):
        raise ValueError('Issuer identity or effective listing segment required for '+code)
    if set(issuer_identity) not in ({'identity'}, {'listing_segment'}):
        raise ValueError('Issuer mapping accepts only identity or listing_segment; official market/code cannot be overridden')
    market = source.get('market', context.get('market'))
    category = source['category']; facts = []; scheduled = None
    if category == 'monthly_revenue':
        _, raw_period = _field(row, '資料年月')
        value = str(raw_period).strip().replace('/', '').replace('-', '')
        if not value.isdigit() or len(value) not in (5, 6): raise ValueError('Invalid monthly source period')
        year, month = _year(value[:-2]), int(value[-2:])
        period = _period(date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1]), f'{year}-{month:02d}')
        field, raw = _field(row, '營業收入-當月營收')
        facts.append(_fact('revenue', raw, field, index, period, context, basis_period='standalone'))
        field, raw = _field(row, '營業收入-去年同月增減(%)', required=False)
        if field:
            facts.append(_fact('revenue_yoy_pct', raw, field, index, period, context, unit='percent', basis_period='standalone'))
        kind = category
    elif category == 'income_statement':
        _, raw_year = _field(row, '年度', 'Year'); _, raw_quarter = _field(row, '季別', 'Season')
        year = _year(raw_year)
        if str(raw_quarter).strip() not in ('1', '2', '3', '4', '01', '02', '03', '04'):
            raise ValueError('Invalid source quarter')
        quarter = int(raw_quarter); month = quarter * 3
        if context.get('basis_period') not in ('standalone', 'ytd'):
            raise ValueError('Statement import needs explicit standalone/ytd basis')
        start = date(year, 1 if context['basis_period'] == 'ytd' else month-2, 1)
        period = _period(start, date(year, month, calendar.monthrange(year, month)[1]), f'{year}Q{quarter}')
        kind = 'annual_report' if quarter == 4 and context['basis_period'] == 'ytd' else 'quarterly_report'
        for metric, aliases, eps, unit in [('revenue', ('營業收入', '收益'), 'not_applicable', None),
                                         ('eps', ('基本每股盈餘（元）', '基本每股盈餘(元)'), 'basic', 'TWD/share'),
                                         ('eps', ('稀釋每股盈餘（元）', '稀釋每股盈餘(元)'), 'diluted', 'TWD/share')]:
            field, raw = _field(row, *aliases, required=False)
            if field: facts.append(_fact(metric, raw, field, index, period, context, eps=eps, unit=unit))
        if not facts: raise ValueError('Statement has no supported numeric fields; unsupported industry layout')
    else:
        kind = category; period = deepcopy(context.get('period'))
        if not isinstance(period, dict): raise ValueError('Original disclosure import needs explicit report/target period')
        if category == 'investor_conference':
            _, raw_scheduled = _field(row, '召開法人說明會日期', '法人說明會日期', '召開日期')
            scheduled = {'date': source_date(raw_scheduled).isoformat(), 'at': None, 'certainty': 'confirmed'}
        for metric, aliases, eps, unit in [('revenue', ('營業收入', '營收'), 'not_applicable', None),
                                         ('eps', ('基本每股盈餘（元）', '基本每股盈餘(元)'), 'basic', 'TWD/share')]:
            field, raw = _field(row, *aliases, required=False)
            if field: facts.append(_fact(metric, raw, field, index, period, context, eps=eps, unit=unit))
    published = {'at': None, 'date': None, 'precision': 'unknown', 'verified': False, 'source_id': None, 'locator': None}
    if category in ('investor_conference', 'preliminary_results'):
        field, raw = _field(row, '發言日期', '公告日期', '發布日期', required=False)
        if field and raw:
            published.update(date=source_date(raw).isoformat(), precision='date', verified=True,
                             source_id='original', locator={'row': index, 'field': field})
    _, title = _field(row, '主旨', '標題', '公司名稱', 'CompanyName', required=False)
    _, source_id = _field(row, '序號', '公告序號', 'SourceEventID', required=False)
    if source_id is not None and str(source_id).strip():
        source_id = f'{code}:{published["date"] or period["label"]}:serial:{source_id}'
    elif category in ('investor_conference', 'preliminary_results'):
        scheduled_date = scheduled['date'] if scheduled else None
        if not published['date'] and not scheduled_date:
            raise ValueError('Disclosure needs a stable source serial or publication/scheduled document identifier')
        _, publication_time = _field(row, '發言時間', '公告時間', '發布時間', required=False)
        _, scheduled_time = _field(row, '召開法人說明會時間', '法人說明會時間', required=False)
        source_id = (f'{market}:{code}:{kind}:{period["label"]}:publication:{published["date"] or ""}:'
                     f'{publication_time or ""}:scheduled:{scheduled_date or ""}:{scheduled_time or ""}')
    else:
        source_id = f'{market}:{code}:{kind}:{period["label"]}'
    revision = deepcopy(context.get('revision', {'kind': 'original', 'supersedes': None}))
    event_id = payload_hash({'source': item['source_id'], 'source_event_id': source_id,
                             'issuer': {'market': market, 'code': code, **issuer_identity},
                             'kind': kind, 'period': period, 'revision': revision})
    result = {'event_id': event_id, 'kind': kind, 'issuer': {'market': market, 'code': code, **issuer_identity},
              'source_event_id': source_id, 'period': period,
              'status': context.get('status', 'scheduled' if category == 'investor_conference' else 'released'),
              'scheduled': scheduled, 'published': published, 'first_seen_at': item['first_seen_at'],
              'retrieved_at': item['retrieved_at'], 'legacy_available_at': context.get('legacy_available_at'),
              'title': str(title or kind), 'industry': row.get('產業別'), 'facts': facts,
              'sources': [deepcopy(source_reference)],
              'revision': revision}
    return result


def normalize_import(item, *, mode, as_of, deadline=None, reconcile=True, row_indices=None):
    required = {'source_id', 'format', 'text', 'raw_sha256', 'url', 'first_seen_at', 'retrieved_at', 'context'}
    if set(item) != required: raise ValueError('Original import fields must match documented contract')
    source = SOURCES.get(item['source_id']) or IMPORT_SOURCES.get(item['source_id'])
    if not source: raise ValueError('Unknown official source adapter')
    official_url(item['url'])
    if item['source_id'] in SOURCES and item['url'] != source['url']:
        raise ValueError('Official import URL must match its fixed source')
    if item['source_id'] in IMPORT_SOURCES and urlsplit(item['url']).path != urlsplit(source['url']).path:
        raise ValueError('MOPS import URL must match its disclosure category')
    if item['format'] not in MEDIA: raise ValueError('Unsupported original import format')
    if not isinstance(item['text'], str): raise ValueError('Original import requires text, never file paths')
    if hashlib.sha256(item['text'].encode('utf-8')).hexdigest() != item['raw_sha256']:
        raise ValueError('Original import raw hash mismatch')
    timestamp(item['first_seen_at']); timestamp(item['retrieved_at'])
    context = item['context']
    if not isinstance(context, dict): raise ValueError('Explicit source context required')
    requested = context.get('issuer_codes')
    if requested is not None and (not isinstance(requested, list) or not 1 <= len(requested) <= 2000
                                  or not all(isinstance(code, str) and 2 <= len(code) <= 12 for code in requested)
                                  or len(set(requested)) != len(requested)):
        raise ValueError('issuer_codes must contain 1 to 2000 distinct issuer code strings')
    requested = set(requested) if requested is not None else None
    rows = source_rows(item['text'], MEDIA[item['format']])
    reference = {'source_id': 'original', 'url': item['url'], 'raw_sha256': item['raw_sha256'],
                 'raw_text': item['text'], 'media_type': MEDIA[item['format']],
                 'retrieved_at': item['retrieved_at'], 'artifact_pointer': None}
    events = []; rejected = []; cache = {}; observed = set(); excluded = 0
    event_rows = []; interrupted = False
    event_reference = {**reference, 'raw_text': None, 'artifact_pointer': 'sha256:'+item['raw_sha256']}
    for index, row in enumerate(rows):
        if deadline is not None and time.monotonic() >= deadline:
            rejected.append({'code': 'SOURCE_NORMALIZE_TIMEOUT', 'message': 'Source conversion timed out; remaining rows unprocessed',
                             'index': index, 'source_id': item['source_id']})
            interrupted = True
            break
        try:
            _, row_code = _field(row, '公司代號', 'SecuritiesCompanyCode', '公司代碼')
            row_code = str(row_code).strip()
            if requested is not None and row_code not in requested:
                excluded += 1
                continue
            observed.add(row_code)
            converted = _convert(row, index, item, source, context, event_reference)
            normalized = normalize_event(converted, mode=mode, as_of=as_of, source_registry=[reference], evidence_cache=cache)
            events.append(normalized)
            event_rows.append(index)
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            rejected.append({'code': 'INVALID_SOURCE_ROW', 'message': str(error)[:1000], 'index': index, 'source_id': item['source_id']})
    gaps = ['Snapshot/import does not establish complete market or historical coverage']
    if reconcile:
        kept, conflicting = reconcile_event_indices(events)
        for index in conflicting:
            rejected.append({'code': 'DOCUMENT_ID_COLLISION', 'message': 'Unresolved document identity collision; all conflicting candidates quarantined; supply an official serial/time identifier',
                             'index': event_rows[index], 'source_id': item['source_id']})
        if conflicting:
            gaps.append('Document identity collision; conflicting candidates quarantined and coverage is partial')
        events = [events[index] for index in kept]
        event_rows = [event_rows[index] for index in kept]
    if row_indices is not None:
        row_indices.extend(event_rows)
    if any(event['published']['precision'] == 'unknown' for event in events):
        gaps.append('Publication time unavailable; extraction dates are not publication evidence')
    if source['category'] in ('investor_conference', 'preliminary_results'):
        gaps.append('Free-text/PDF numerical claims require explicit field/page evidence; no inferred financial facts')
    missing = sorted(requested - observed) if requested is not None else []
    if interrupted:
        gaps.append('Conversion timed out; remaining rows and requested issuer coverage are unresolved')
    if missing and not interrupted:
        gaps.append('Requested issuers absent from this official source: '+','.join(missing))
        rejected.append({'code': 'MISSING_REQUESTED_ISSUER', 'message': 'Requested issuers absent: '+','.join(missing),
                         'source_id': item['source_id']})
    coverage = {'source_id': item['source_id'], 'status': 'failed' if rejected else 'succeeded',
                'event_count': len(events), 'gaps': gaps,
                'error': ('Source conversion timed out; partial evidence retained' if interrupted
                          else 'Partial source conversion or missing requested issuers' if rejected else None),
                'raw_sha256': item['raw_sha256'],
                'scope': 'selected_issuers' if requested is not None else 'full_source',
                'requested_codes': sorted(requested) if requested is not None else [], 'missing_codes': missing,
                'excluded_row_count': excluded}
    return events, coverage, rejected, reference


def unavailable_coverage():
    return [{'source_id': market.lower()+'_'+kind, 'status': 'unavailable', 'event_count': 0,
             'gaps': ['No verified bulk endpoint; use original MOPS JSON/CSV/HTML import with publication and numeric evidence'],
             'error': None} for market in ('TWSE', 'TPEX') for kind in ('investor_conference', 'preliminary_results')]


def _worker_main():
    if len(sys.argv) != 3 or sys.argv[1] != '--fetch-worker' or sys.argv[2] not in SOURCES:
        print('Only registered official fetch worker operations are accepted', file=sys.stderr)
        return 2
    try:
        result = _download_official(sys.argv[2])
        sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False, allow_nan=False,
                                           separators=(',', ':')).encode('utf-8'))
        return 0
    except (ValueError, TypeError, KeyError, OSError) as error:
        print(str(error)[:1000], file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(_worker_main())
