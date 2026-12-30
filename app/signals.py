"""Conservative posting evidence; mentions are not immigration eligibility predictions."""
import html
import re

from app.entry_level import classify
from app.requirements import screen

_INTERVAL_MAP = {
    'hr': 'hour', 'hrs': 'hour', 'hour': 'hour', 'hourly': 'hour',
    'yr': 'year', 'yrs': 'year', 'year': 'year', 'yearly': 'year',
    'annual': 'year', 'annually': 'year', 'annum': 'year',
    'month': 'month', 'monthly': 'month', 'mo': 'month',
}

_BLOCK_TAG_RE = re.compile(r'<\s*/?\s*(?:p|li|ul|ol|div|br|tr|td|th|h[1-6]|section|article)\b[^>]*>', re.I)

_NON_SALARY_NUM_RE = re.compile(
    r'^\s*(?:[mbt]\b|million|billion|trillion)',
    re.I,
)
_NON_SALARY_CTX_RE = re.compile(
    r'\b(arr|mrr|revenue|funding|valuation|raised|invested|invest|market cap|'
    r'series [a-f]|seed round|gmv|bookings|savings|budget|transaction volume)\b',
    re.I,
)
_EQUITY_PREFIX_RE = re.compile(
    r'\b(new hire equity|equity grant|annual refresh|rsu|stock option|sign[- ]?on bonus|'
    r'signing bonus|equity|stipend|allowance|reimbursement|commission|bonus)\b',
    re.I,
)
_UNIT_TOKEN = r'(?:hour|hourly|hr|hrs|year|yearly|yr|yrs|annum|annually|annual|month|monthly|mo)'


def _normalize_interval(value):
    if not value:
        return None
    cleaned = str(value).strip().lower()
    if cleaned in _INTERVAL_MAP:
        return _INTERVAL_MAP[cleaned]
    if cleaned in {'1 year', 'per year'}:
        return 'year'
    if cleaned in {'1 hour', 'per hour'}:
        return 'hour'
    if cleaned in {'1 month', 'per month'}:
        return 'month'
    return cleaned


def _parse_amount(token, inherit_k=False):
    raw = token.lower().replace(',', '').strip()
    has_k = 'k' in raw
    number = float(raw.replace('k', '').strip())
    if has_k or inherit_k:
        number *= 1000
    return number


def _is_plausible_pay(lo, hi, interval):
    if hi <= 0 or lo > hi or lo < 0:
        return False
    if interval == 'year':
        return hi >= 15000 and hi <= 5_000_000
    if interval == 'hour':
        return hi >= 7 and hi <= 1000
    if interval == 'month':
        return hi >= 500 and hi <= 250_000
    # Unstated interval: require at least $15 to filter out "$0-$10" / token-price noise.
    return hi >= 15


def _fix_missing_zero(lo, hi):
    """Correct unmistakable employer missing-zero typos like '$20,400 - $264,000' or '$240,00 - $250,000'."""
    if 0 < lo < 50_000 and 100_000 <= hi < 600_000 and lo * 5 <= hi:
        scaled = lo * 10
        if 0.45 * hi <= scaled <= 0.99 * hi:
            return scaled, True
    return lo, False


def _dedupe_salaries(salaries):
    """Collapse duplicate salary ranges while keeping the richest record (structured + currency + interval)."""
    def rank(item):
        return (
            1 if item.get('source') == 'structured' else 0,
            1 if item.get('currency') else 0,
            1 if item.get('interval') else 0,
            1 if item.get('kind') == 'fixed' else 0,
        )

    best_by_key = {}
    for item in salaries:
        lo, hi = item.get('min'), item.get('max')
        if not isinstance(lo, int | float) or not isinstance(hi, int | float):
            continue
        key = (round(float(lo), 2), round(float(hi), 2), item.get('interval') or None)
        existing = best_by_key.get(key)
        if existing is None or rank(item) > rank(existing):
            best_by_key[key] = item

    # Also drop an interval=None duplicate if the exact same (min, max) exists WITH a known interval.
    with_interval = {
        (round(float(it['min']), 2), round(float(it['max']), 2))
        for it in best_by_key.values()
        if it.get('interval')
    }
    cleaned = []
    for item in best_by_key.values():
        pair = (round(float(item['min']), 2), round(float(item['max']), 2))
        if not item.get('interval') and pair in with_interval:
            continue
        cleaned.append(item)
    return cleaned


def extract_department(raw):
    """Extract normalized department/team string from any supported ATS raw payload."""
    if not isinstance(raw, dict):
        return ''
    parts = []
    depts = raw.get('departments')
    if isinstance(depts, list):
        for d in depts:
            if isinstance(d, dict) and d.get('name'):
                parts.append(str(d['name']))
            elif isinstance(d, str):
                parts.append(d)
    cats = raw.get('categories')
    if isinstance(cats, dict):
        for key in ('department', 'team'):
            if cats.get(key):
                parts.append(str(cats[key]))
    for key in ('department', 'team', 'job_category', 'business_category'):
        val = raw.get(key)
        if isinstance(val, dict):
            label = val.get('label') or val.get('name')
            if label:
                parts.append(str(label))
        elif isinstance(val, str) and val.strip():
            parts.append(val.strip())
    return ' · '.join(dict.fromkeys(p.strip() for p in parts if p and p.strip()))[:200]


def extract_plain_text(raw):
    parts = [raw.get(k, '') for k in ('content', 'descriptionPlain', 'descriptionBodyPlain',
             'description', 'additionalPlain', 'basic_qualifications', 'preferred_qualifications')]
    parts += [item.get('content', '') for item in raw.get('lists', [])]
    detail = raw.get('_detail') or raw
    if '_detail' in raw:
        parts += [detail.get(k, '') for k in ('content', 'descriptionPlain', 'description')]
    sections = (detail.get('jobAd') or {}).get('sections') or {}
    parts += [s.get('text', '') for s in sections.values() if isinstance(s, dict)]
    text = html.unescape(html.unescape('\n'.join(p for p in parts if isinstance(p, str))))
    text = _BLOCK_TAG_RE.sub('\n', text)
    text = re.sub(r'<[^>]+>', ' ', text)
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in text.splitlines()]
    return '\n'.join(line for line in lines if line)


def enrich(raw, url, is_us=None):
    raw = raw or {}
    text = extract_plain_text(raw)
    flat_text = re.sub(r'\s+', ' ', text).strip()
    sentences = [s.strip() for s in re.split(r'(?<=[.!?;])\s+|\n+', text) if s.strip()]
    department = extract_department(raw)

    # Case-sensitive acronyms prevent "opt-in" / "opt out" / "opt to" false positives.
    training_re = re.compile(r'\b(?:OPT|CPT)\b|(?:optional|curricular) practical training')
    training_phrase_re = re.compile(r'(?:optional|curricular) practical training', re.I)
    sponsor_re = re.compile(r'sponsor|\bH-?1B\b', re.I)

    def _mentions_training(value):
        return bool(training_re.search(value) or training_phrase_re.search(value))

    evidence = [s[:700] for s in sentences if sponsor_re.search(s) or _mentions_training(s)]
    denial = (r"\b(no|not|cannot|unable|without|won['’]?t|don['’]?t|do not|does not|incapable of)\b.{0,65}sponsor"
              r"|sponsor(?:ship|ing)?.{0,45}\b(not available|not provided|not offered|unavailable)\b")
    no_need = r"\bno\s+(?:visa\s+)?sponsorship\s+(?:is\s+)?required\b"
    offer = (
        r"\b(offer|offers|provide|provides|available|will|can|supports?|accepts?)\b"
        r".{0,35}(?:visa |immigration |h-?1b )?sponsorship"
        r"|\bwe\s+sponsor\b|\bsponsors?\s+h-?1b\b"
        r"|sponsorship.{0,25}\b(available|provided|offered)\b"
    )

    negative = any(re.search(denial, s, re.I) and not re.search(no_need, s, re.I) for s in evidence)
    positive = any(
        re.search(offer, s, re.I) and not (re.search(denial, s, re.I) and not re.search(no_need, s, re.I))
        for s in evidence
    )
    status = ('conflicting' if negative and positive else 'not_offered' if negative
              else 'offered' if positive else 'unknown')

    salaries = []
    comp = raw.get('compensation') or {}
    for item in comp.get('summaryComponents', []):
        if item.get('compensationType') == 'Salary':
            lo, hi = item.get('minValue'), item.get('maxValue')
            iv = _normalize_interval(item.get('interval'))
            cur = item.get('currencyCode')
            note = None
            if isinstance(lo, int | float) and isinstance(hi, int | float):
                # Fix structured ATS anomalies: e.g. $19-$21 tagged "year" (hourly) or $230-$350 tagged "year" ($K).
                if iv == 'year' and 7 <= hi <= 150 and re.search(r'\b(hourly|per hour|/hr)\b', flat_text, re.I):
                    iv = 'hour'
                    note = 'unit_normalized_hour'
                elif iv == 'year' and 50 <= lo <= hi <= 1500:
                    lo, hi = lo * 1000, hi * 1000
                    note = 'scaled_thousands'
            entry = {'min': lo, 'max': hi, 'currency': cur, 'interval': iv, 'source': 'structured'}
            if note:
                entry['note'] = note
            salaries.append(entry)

    salary_evidence = []
    # Supports both "$120,000 - $150,000/year" and Amazon's "$156,229/year to $184,800/year".
    pay_pattern = (
        r'\$\s*([\d,]+(?:\.\d+)?\s*[kK]?)'
        r'(?:\s*(?:/|per\s+)?(' + _UNIT_TOKEN + r'))?'
        r'\s*(?:-|–|—|to)\s*\$?\s*'
        r'([\d,]+(?:\.\d+)?\s*[kK]?)'
        r'(?:(?:\s*USD)?(?:\s*(?:per|/|a))?\s*(' + _UNIT_TOKEN + r'))?'
    )
    us_hint = (
        bool(is_us)
        or ('United States' in flat_text)
        or ('amazon.jobs' in (url or '') and raw.get('country_code') == 'USA')
    )
    range_spans = []
    for match in re.finditer(pay_pattern, flat_text, re.I):
        after_end = flat_text[match.end():match.end() + 24]
        if _NON_SALARY_NUM_RE.search(after_end):
            continue
        clause = flat_text[max(0, match.start() - 80):match.end() + 80]
        if _NON_SALARY_CTX_RE.search(clause):
            continue
        near_prefix_raw = flat_text[max(0, match.start() - 55):match.start()]
        near_prefix = re.split(r'[.!?;]\s*', near_prefix_raw)[-1]
        eq_match = _EQUITY_PREFIX_RE.search(near_prefix)
        if eq_match:
            after_eq = near_prefix[eq_match.end():]
            if not re.search(r'\b(?:base\s+(?:salary|pay)|salary\s+range|annual\s+salary)\b', after_eq, re.I):
                continue
        context = flat_text[max(0, match.start() - 100):match.end() + 100]
        if not re.search(r'pay|salary|compensation|base|hour|annual|year|wage|range', context, re.I):
            continue
        hi_has_k = 'k' in match[3].lower()
        lo_has_k = 'k' in match[1].lower()
        lo_raw = _parse_amount(match[1])
        hi = _parse_amount(match[3])
        inherit = hi_has_k and not lo_has_k and lo_raw < 1000 and lo_raw * 1000 <= hi
        lo = _parse_amount(match[1], inherit_k=True) if inherit else lo_raw
        lo, typo_fixed = _fix_missing_zero(lo, hi)
        interval = _normalize_interval(match[4] or match[2])
        if not _is_plausible_pay(lo, hi, interval):
            continue
        range_spans.append(match.span())
        has_usd = 'USD' in match[0].upper() or 'USD' in context.upper() or us_hint
        currency = 'USD' if has_usd else None
        sal_entry = {
            'min': lo, 'max': hi, 'currency': currency,
            'interval': interval, 'source': 'posting_text',
        }
        if typo_fixed:
            sal_entry['note'] = 'employer_typo_normalized'
        salaries.append(sal_entry)
        salary_evidence.append(context)

    fixed_pattern = r'\$\s*([\d,]+(?:\.\d+)?\s*[kK]?)(?![\d,])'
    for match in re.finditer(fixed_pattern, flat_text):
        if any(start <= match.start() < end for start, end in range_spans):
            continue
        after_end = flat_text[match.end():match.end() + 24]
        if _NON_SALARY_NUM_RE.search(after_end):
            continue
        context = flat_text[max(0, match.start() - 90):match.end() + 90]
        if _NON_SALARY_CTX_RE.search(context):
            continue
        prefix_full = flat_text[max(0, match.start() - 75):match.start()]
        prefix = re.split(r'[.!?;]\s*', prefix_full)[-1]
        suffix = flat_text[match.end():match.end() + 60]
        if not re.search(r'salary|base pay|compensation|hourly (?:rate|pay)|annual pay|starting pay', prefix, re.I):
            continue
        if _EQUITY_PREFIX_RE.search(prefix):
            continue
        value = _parse_amount(match[1])
        unit_re = r'\b(' + _UNIT_TOKEN + r')\b'
        unit = re.search(unit_re, suffix, re.I)
        if not unit:
            unit = re.search(r'\b(hourly|annual|yearly|monthly)\b', prefix, re.I)
        interval = _normalize_interval(unit[1]) if unit else None
        if not _is_plausible_pay(value, value, interval):
            continue
        currency = 'USD' if 'USD' in context.upper() or us_hint else None
        salaries.append({'min': value, 'max': value, 'kind': 'fixed',
                         'currency': currency,
                         'interval': interval, 'source': 'posting_text'})
        salary_evidence.append(context)

    unique_salaries = _dedupe_salaries(salaries)
    entry, starts = classify(text)
    return {'entry_level': entry, 'start_dates': starts, 'requirements': screen(text),
            'salary': {'ranges': unique_salaries, 'evidence': list(dict.fromkeys(salary_evidence))[:8]},
            'sponsorship': {'status': status, 'evidence': evidence[:8]},
            'opt': {'mentioned': _mentions_training(text),
                    'status': 'unknown'}, 'source_url': url,
            'department': department,
            'description_available': bool(text),
            'description_excerpt': flat_text[:1200] if flat_text else ''}
