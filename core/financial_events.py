"""Financial event evidence and availability rules, independent of product storage."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import csv
import hashlib
from html.parser import HTMLParser
import io
import ipaddress
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
MAX_BYTES = 24 * 1024 * 1024
MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_SOURCES = 2000
OFFICIAL_HOSTS = frozenset({'openapi.twse.com.tw', 'www.twse.com.tw', 'twse.com.tw',
                          'www.tpex.org.tw', 'tpex.org.tw', 'mops.twse.com.tw',
                          'mopsov.twse.com.tw', 'mopsfin.twse.com.tw', 'doc.twse.com.tw'})
KINDS = ('monthly_revenue', 'quarterly_report', 'annual_report', 'investor_conference', 'preliminary_results')
TAIPEI = ZoneInfo('Asia/Taipei')
TIMESTAMP = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$')
SCALES = {'TWD': ('TWD', Decimal(1)), 'thousand_TWD': ('TWD', Decimal(1000)),
          'million_TWD': ('TWD', Decimal(1000000)), 'TWD/share': ('TWD/share', Decimal(1)),
          'percent': ('percent', Decimal(1)), 'ratio': ('ratio', Decimal(1)),
          'shares': ('shares', Decimal(1)), 'thousand_shares': ('shares', Decimal(1000))}


def finite_tree(value, *, max_depth=32):
    """Bound depth, item count and serialized bytes before hashing or validating."""
    count = 0
    def visit(item, depth):
        nonlocal count
        count += 1
        if depth > max_depth or count > 2000000:
            raise ValueError('JSON exceeds depth or item bound')
        if item is None or type(item) is bool:
            return
        if type(item) is int and item.bit_length() <= 1024:
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) is str and len(item) <= MAX_SOURCE_BYTES:
            return
        if type(item) is list:
            for child in item:
                visit(child, depth + 1)
            return
        if type(item) is dict and all(type(key) is str and len(key) <= 4096 for key in item):
            for child in item.values():
                visit(child, depth + 1)
            return
        raise ValueError('Only bounded finite JSON values are accepted')
    visit(value, 0)
    if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')) > MAX_BYTES:
        raise ValueError('JSON exceeds 24 MiB bound')


def payload_hash(value, *, max_depth=32):
    finite_tree(value, max_depth=max_depth)
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def timestamp(value):
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        raise ValueError('Timestamp requires exact RFC3339 time and timezone')
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)
    except ValueError as error:
        raise ValueError('Invalid timestamp') from error


def iso(value):
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def official_url(value, *, reference_only=False):
    if not isinstance(value, str) or len(value) > 4096 or re.search(r'[\s\\\x00-\x1f]', value):
        raise ValueError('Source URL must be official HTTPS')
    parsed = urlsplit(value)
    host = parsed.hostname or ''
    if (parsed.scheme != 'https' or (not reference_only and host not in OFFICIAL_HOSTS) or parsed.username is not None
            or parsed.password is not None or parsed.port not in (None, 443) or parsed.fragment):
        raise ValueError('Source URL must be official HTTPS without credentials or fragment')
    if reference_only:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if ('.' not in host or host.endswith(('.localhost', '.local', '.internal', '.invalid'))
                    or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', host)):
                raise ValueError('Source reference needs a public HTTPS hostname')
        else:
            raise ValueError('IP addresses cannot identify source references')
    return value


def number(value):
    if value is None or (isinstance(value, str) and value.strip() in ('', '--', '-', 'N/A', '不適用')):
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError('Fact must be numeric or missing, never boolean')
    text = str(value).strip().replace(',', '')
    if text.startswith('(') and text.endswith(')'):
        text = '-' + text[1:-1]
    try:
        result = Decimal(text)
    except InvalidOperation as error:
        raise ValueError('Invalid numeric field') from error
    if not result.is_finite() or abs(result) > Decimal('1e100'):
        raise ValueError('Numeric field must be bounded and finite')
    return result


def source_date(value):
    """Official exports use either ISO or ROC dates; never use extraction dates."""
    text = str(value).strip()
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', text): return date.fromisoformat(text)
    parts = re.fullmatch(r'(\d{2,4})[/-](\d{1,2})[/-](\d{1,2})', text)
    if parts:
        year, month, day = map(int, parts.groups())
    elif re.fullmatch(r'\d{7,8}', text):
        year, month, day = int(text[:-4]), int(text[-4:-2]), int(text[-2:])
    else: raise ValueError('Unsupported original date')
    return date(year + 1911 if year < 1911 else year, month, day)


def strict_json(text):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON field')
            result[key] = value
        return result
    try:
        result = json.loads(text.lstrip('\ufeff'), object_pairs_hook=unique,
                            parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))
    except (TypeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError('Malformed source JSON') from error
    finite_tree(result)
    return result


class _Table(HTMLParser):
    """Read a single flat original disclosure table without executing markup."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []; self.rows = None; self.row = None; self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            if self.rows is not None:
                raise ValueError('Nested tables need a source-specific layout')
            self.rows = []
        elif self.rows is not None and tag == 'tr': self.row = []
        elif self.row is not None and tag in ('th', 'td'):
            if any(k in ('rowspan', 'colspan') and v != '1' for k, v in attrs):
                raise ValueError('Merged headers need a source-specific layout')
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None: self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None:
            self.row.append(''.join(self.cell).strip()); self.cell = None
        elif tag == 'tr' and self.row is not None:
            if self.row: self.rows.append(self.row)
            self.row = None
        elif tag == 'table' and self.rows is not None:
            self.tables.append(self.rows); self.rows = None


def source_rows(text, media_type):
    if not isinstance(text, str) or len(text.encode('utf-8')) > MAX_SOURCE_BYTES:
        raise ValueError('Source text exceeds 4 MiB')
    if media_type == 'application/json':
        rows = strict_json(text)
        if not isinstance(rows, list):
            raise ValueError('Official JSON must be an array of rows')
    else:
        if media_type == 'text/csv':
            try:
                matrix = list(csv.reader(io.StringIO(text.lstrip('\ufeff')), strict=True))
            except csv.Error as error:
                raise ValueError('Malformed official CSV') from error
        elif media_type == 'text/html':
            parser = _Table(); parser.feed(text); parser.close()
            if len(parser.tables) != 1 or parser.rows is not None:
                raise ValueError('Expected one complete official disclosure table')
            matrix = parser.tables[0]
        else: raise ValueError('Unsupported original source format')
        if len(matrix) < 2 or not matrix[0] or len(set(matrix[0])) != len(matrix[0]):
            raise ValueError('Official table is empty or has ambiguous headers')
        if any(len(row) != len(matrix[0]) for row in matrix[1:]):
            raise ValueError('Partial official table row')
        rows = [dict(zip(matrix[0], row)) for row in matrix[1:]]
    if not rows or len(rows) > 10000 or not all(isinstance(row, dict) and row for row in rows):
        raise ValueError('Empty or malformed response does not establish source coverage')
    return rows


def evidence(source, locator, cache=None):
    text = source.get('raw_text')
    if text is None or 'page' in locator:
        return False, None
    if 'pointer' in locator:
        if source['media_type'] != 'application/json':
            raise ValueError('JSON pointer requires JSON evidence')
        key = ('json', source['raw_sha256'])
        value = cache.get(key) if cache is not None else None
        if value is None:
            value = strict_json(text)
            if cache is not None: cache[key] = value
        try:
            for part in locator['pointer'].split('/')[1:]:
                key = part.replace('~1', '/').replace('~0', '~')
                value = value[int(key)] if isinstance(value, list) else value[key]
        except (IndexError, KeyError, ValueError, TypeError) as error:
            raise ValueError('Evidence pointer does not resolve') from error
        return True, value
    key = ('rows', source['raw_sha256'], source['media_type'])
    rows = cache.get(key) if cache is not None else None
    if rows is None:
        rows = source_rows(text, source['media_type'])
        if cache is not None: cache[key] = rows
    try:
        return True, rows[locator['row']][locator['field']]
    except (KeyError, IndexError) as error:
        raise ValueError('Evidence row/field does not resolve') from error


@lru_cache(maxsize=3)
def _validator(name):
    schema_name = 'request' if name == 'source' else name
    schema = json.loads((ROOT/'contracts/financial-research/v1'/f'{schema_name}.schema.json').read_text(encoding='utf-8'))
    if name == 'source':
        schema = schema['$defs']['event']['properties']['sources']['items']
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate_schema(value, name):
    finite_tree(value)
    error = next(_validator(name).iter_errors(value), None)
    if error:
        raise ValueError('Financial contract: ' + error.message[:1000])


def validate_source(source, *, evidence_cache=None):
    """One metadata/content boundary for embedded sources and shared registries."""
    validate_schema(source, 'source')
    official_url(source['url'], reference_only=True)
    timestamp(source['retrieved_at'])
    if source['raw_text'] is not None:
        content = source['raw_text'].encode('utf-8')
        if len(content) > MAX_SOURCE_BYTES:
            raise ValueError('Source text exceeds 4 MiB UTF-8 byte bound')
        key = ('hash', source['raw_sha256'], source['raw_text'])
        if evidence_cache is None or key not in evidence_cache:
            if hashlib.sha256(content).hexdigest() != source['raw_sha256']:
                raise ValueError('Raw source hash mismatch')
            if evidence_cache is not None:
                evidence_cache[key] = True


def _period(period):
    start, end = date.fromisoformat(period['start']), date.fromisoformat(period['end'])
    if start > end:
        raise ValueError('Period start must precede period end')
    return start, end


def _publication_locator(locator):
    """Recognize publication semantics throughout a source path, not just its leaf."""
    if 'pointer' in locator:
        parts = [part.replace('~1', '/').replace('~0', '~')
                 for part in locator['pointer'].split('/')[1:]]
    else:
        parts = [locator['field']]
    parts = [re.sub(r'[\W_]+', '', part.casefold()) for part in parts if not part.isdigit()]
    prohibited = ('period', 'extract', 'retriev', 'firstseen', 'acqui', 'snapshot',
                  'reportdate', 'reportingdate', 'fiscalyear', 'asof', '出表', '報表日期',
                  '報告期間', '資料年月', '年度', '季別', '截止日期', '擷取', '取得日期')
    if any(any(term in part for term in prohibited) for part in parts):
        raise ValueError('Extraction metadata or report period cannot prove publication')
    explicit = {'publication', 'publishedat', 'publisheddate', 'publicationdate',
                'publicationtime', 'datepublished', 'announcementdate', 'announcementtime',
                'announcedat', 'announceddate', 'releasedat', 'releasedate', 'disclosedat',
                'disclosuredate', '發言日期', '公告日期', '發布日期', '發佈日期', '公告時間'}
    containers = {'publication', 'published', 'announcement', 'disclosure', 'release'}
    nested = (len(parts) >= 2 and parts[-2] in containers
              and parts[-1] in {'at', 'date', 'time', 'timestamp'})
    if not parts or (parts[-1] not in explicit and not nested):
        raise ValueError('Publication proof requires an explicit publication field or container')


def reconcile_event_indices(events):
    """Return unique candidate indices and quarantine every ambiguous identity group.

    Event IDs and source document identities are aliases. Acquisition metadata,
    raw snapshot hashes and proof locations are deliberately outside the claims
    comparison, so a refreshed snapshot does not manufacture a new document.
    """
    parents = list(range(len(events))); aliases = {}; claims = []

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, event in enumerate(events):
        identity = {key: event[key] for key in ('issuer', 'kind', 'source_event_id', 'period', 'revision')}
        for alias in (('event', event['event_id']), ('document', payload_hash(identity))):
            if alias in aliases:
                parents[root(index)] = root(aliases[alias])
            else:
                aliases[alias] = index
        claim = {key: event[key] for key in ('kind', 'issuer', 'source_event_id', 'period', 'status',
                                             'scheduled', 'legacy_available_at', 'title', 'industry', 'revision')}
        claim['published'] = {key: event['published'][key] for key in ('at', 'date', 'precision')}
        claim['facts'] = sorted((
            {key: fact[key] for key in ('metric', 'value', 'currency', 'unit', 'original', 'period', 'basis')}
            for fact in event['facts']), key=payload_hash)
        claims.append(payload_hash(claim))
    groups = {}
    for index in range(len(events)):
        groups.setdefault(root(index), []).append(index)
    kept = []; conflicting = []
    for indices in groups.values():
        if len({claims[index] for index in indices}) > 1:
            conflicting.extend(indices)
        else:
            kept.append(indices[0])
    return sorted(kept), sorted(conflicting)


def normalize_event(record, *, mode='historical_replay', as_of, source_registry=(), evidence_cache=None):
    """Validate evidence and compute availability; never infer a publication time."""
    if mode not in ('historical_replay', 'live'):
        raise ValueError('Unknown availability mode')
    finite_tree(record)
    schema = _validator('request').schema['$defs']['event']
    error = next(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(record), None)
    if error: raise ValueError('Financial event: ' + error.message[:1000])
    item = deepcopy(record)
    as_of_time = timestamp(as_of)
    first_seen, retrieved = timestamp(item['first_seen_at']), timestamp(item['retrieved_at'])
    if first_seen > retrieved:
        raise ValueError('first_seen_at cannot follow retrieved_at')
    item['first_seen_at'], item['retrieved_at'] = iso(first_seen), iso(retrieved)
    floor = timestamp(item['legacy_available_at']) if item['legacy_available_at'] else None
    item['legacy_available_at'] = iso(floor)
    _period(item['period'])
    issuer = item['issuer']
    if 'listing_segment' in issuer:
        segment = issuer['listing_segment']
        if segment['end'] and date.fromisoformat(segment['start']) > date.fromisoformat(segment['end']):
            raise ValueError('Invalid effective listing segment')
    sources = {}
    registry = {source['raw_sha256']: source for source in source_registry}
    cache = evidence_cache if evidence_cache is not None else {}
    for source in item['sources']:
        source['retrieved_at'] = iso(timestamp(source['retrieved_at']))
        if timestamp(source['retrieved_at']) > retrieved:
            raise ValueError('Event retrieval cannot predate its source')
        if source['source_id'] in sources: raise ValueError('Duplicate source identity')
        resolved = {**source, 'raw_text': None if source['media_type'] == 'application/pdf' else
                    source['raw_text'] if source['raw_text'] is not None
                    else registry.get(source['raw_sha256'], {}).get('raw_text')}
        validate_source(resolved, evidence_cache=cache)
        sources[source['source_id']] = resolved
    publication = item['published']; precise = None; release_day = None
    if publication['precision'] == 'timestamp':
        if publication['date'] is not None or publication['at'] is None:
            raise ValueError('Precise publication requires only at')
        precise = timestamp(publication['at']); release_day = precise.astimezone(TAIPEI).date()
    elif publication['precision'] == 'date':
        if publication['at'] is not None or publication['date'] is None:
            raise ValueError('Date publication requires only date')
        release_day = date.fromisoformat(publication['date'])
    elif publication['at'] is not None or publication['date'] is not None or publication['verified']:
        raise ValueError('Unknown publication cannot claim a time or verification')
    if publication['source_id'] is not None and publication['source_id'] not in sources:
        raise ValueError('Publication references missing source')
    if publication['verified']:
        if not publication['source_id'] or not publication['locator']:
            raise ValueError('Verified publication needs raw evidence linkage')
        proven, raw = evidence(sources[publication['source_id']], publication['locator'], cache)
        if not proven:
            publication['verified'] = False
        else:
            _publication_locator(publication['locator'])
            if publication['precision'] == 'timestamp' and timestamp(raw) != precise:
                raise ValueError('Publication timestamp evidence mismatch')
            if publication['precision'] == 'date' and source_date(raw).isoformat() != publication['date']:
                raise ValueError('Publication date evidence mismatch')
    if precise: publication['at'] = iso(precise)
    if item['scheduled'] is not None:
        scheduled = item['scheduled']
        if scheduled['at']:
            scheduled_time = timestamp(scheduled['at'])
            if scheduled['date'] and scheduled_time.astimezone(TAIPEI).date().isoformat() != scheduled['date']:
                raise ValueError('Scheduled time and date disagree')
            scheduled['at'] = iso(scheduled_time)
        elif not scheduled['date']: raise ValueError('Scheduled event needs date or exact time')
    revision = item['revision']
    if (revision['kind'] == 'original') != (revision['supersedes'] is None):
        raise ValueError('Revisions require an earlier event identity')
    if revision['supersedes'] == item['event_id']:
        raise ValueError('Event cannot supersede itself')
    if revision['kind'] == 'cancellation' and item['status'] != 'cancelled':
        raise ValueError('Cancellation revision must be cancelled')
    historical = None
    if publication['verified']:
        historical = precise if precise else datetime.combine(release_day + timedelta(days=1), time.min, TAIPEI).astimezone(timezone.utc)
        if floor: historical = max(historical, floor)
    live = max(historical, first_seen) if historical else None
    selected = live if mode == 'live' else historical
    item['availability'] = {'historical_at': iso(historical), 'live_at': iso(live), 'selected_at': iso(selected),
                            'status': 'verified' if historical else 'pending', 'mode': mode}
    if (item['status'] == 'released' and release_day and item['kind'] in
            ('monthly_revenue', 'quarterly_report', 'annual_report', 'preliminary_results')
            and date.fromisoformat(item['period']['end']) >= release_day):
        raise ValueError('Actual financial event period must end before release')
    for fact in item['facts']:
        _, end = _period(fact['period']); basis = fact['basis']; proof = fact['proof']
        basis.setdefault('accounting_standard', 'unknown')
        if basis['nature'] == 'actual' and end >= (release_day or first_seen.astimezone(TAIPEI).date()):
            raise ValueError('Actual fact period must end before release; use guidance for future periods')
        if fact['metric'] == 'eps' and (basis['eps'] == 'not_applicable' or fact['unit'] != 'TWD/share'):
            raise ValueError('EPS requires explicit basic/diluted and per-share units')
        if fact['metric'] != 'eps' and basis['eps'] != 'not_applicable':
            raise ValueError('Only EPS facts can carry basic/diluted EPS basis')
        original = fact['original']; unit, scale = SCALES[original['unit']]
        if fact['unit'] != unit or fact['currency'] != original['currency']:
            raise ValueError('Original and normalized units/currency disagree')
        money = unit.startswith('TWD')
        if money != (fact['currency'] == 'TWD'):
            raise ValueError('Unit/currency mismatch')
        raw_number, normalized = number(original['value']), number(fact['value'])
        if (raw_number is None) != (normalized is None) or (raw_number is not None and raw_number * scale != normalized):
            raise ValueError('Original and normalized amounts disagree')
        if proof['source_id'] not in sources:
            raise ValueError('Numeric proof references missing source')
        numeric_verified = False
        if proof['verified']:
            proven, raw = evidence(sources[proof['source_id']], proof['locator'], cache)
            if proven:
                if raw != proof['raw_value'] or number(raw) != raw_number:
                    raise ValueError('Numeric raw evidence mismatch')
                numeric_verified = raw_number is not None
            else:
                proof['verified'] = False
        fact['numeric_verified'] = numeric_verified
        fact['eligible_for_trading'] = bool(numeric_verified and selected and selected <= as_of_time
                                            and item['status'] == 'released' and basis['nature'] == 'actual')
    return item
