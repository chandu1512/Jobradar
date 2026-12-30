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


_NON_SALARY_NUM_RE = re.compile(
    r'^\s*(?:[mbt]\b|million|billion|trillion)',
    re.I,
)
_NON_SALARY_CTX_RE = re.compile(
    r'\b(arr|mrr|revenue|funding|valuation|raised|invested|invest|market cap|'
    r'series [a-f]|seed round|gmv|bookings|savings|budget|transaction volume)\b',
    re.I,
)
_UNIT_TOKEN = r'(?:hour|hourly|hr|hrs|year|yearly|yr|yrs|annum|annually|annual|month|monthly|mo)'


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


def enrich(raw, url, is_us=None):
    text = extract_plain_text(raw)
    flat_text = re.sub(r'\s+', ' ', text).strip()
    sentences = [s.strip() for s in re.split(r'(?<=[.!?;])\s+|\n+', text) if s.strip()]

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
            salaries.append({'min': item.get('minValue'), 'max': item.get('maxValue'),
                             'currency': item.get('currencyCode'),
                             'interval': _normalize_interval(item.get('interval')),
                             'source': 'structured'})
    salary_evidence = []
    # Supports both "$120,000 - $150,000/year" and Amazon's "$156,229/year to $184,800/year".
    pay_pattern = (
        r'\$\s*([\d,]+(?:\.\d+)?\s*[kK]?)'
        r'(?:\s*(?:/|per\s+)?(' + _UNIT_TOKEN + r'))?'
        r'\s*(?:-|–|—|to)\s*\$?\s*'
        r'([\d,]+(?:\.\d+)?\s*[kK]?)'
        r'(?:\s*(?:USD|per|/|a)?\s*(' + _UNIT_TOKEN + r'))?'
    )
    us_hint = (
        bool(is_us)
        or ('United States' in flat_text)
        or ('amazon.jobs' in (url or '') and raw.get('country_code') == 'USA')
    )
    range_spans = []
    for match in re.finditer(pay_pattern, flat_text, re.I):
        # Reject revenue/funding figures such as "$0 to $55M+ in ARR" or "$2M to $5M raised".
        after_end = flat_text[match.end():match.end() + 24]
        if _NON_SALARY_NUM_RE.search(after_end):
            continue
        clause = flat_text[max(0, match.start() - 80):match.end() + 80]
        if _NON_SALARY_CTX_RE.search(clause):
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
        interval = _normalize_interval(match[4] or match[2])
        if not _is_plausible_pay(lo, hi, interval):
            continue
        range_spans.append(match.span())
        has_usd = 'USD' in match[0].upper() or 'USD' in context.upper() or us_hint
        currency = 'USD' if has_usd else None
        salaries.append({'min': lo, 'max': hi, 'currency': currency,
                         'interval': interval, 'source': 'posting_text'})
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
        # Scope lookback to the current sentence/clause so an earlier bonus sentence does not hide base pay.
        prefix = re.split(r'[.!?;]\s*', prefix_full)[-1]
        suffix = flat_text[match.end():match.end() + 60]
        # Require salary context; do not turn signing bonuses or benefits into base pay.
        if not re.search(r'salary|base pay|compensation|hourly (?:rate|pay)|annual pay|starting pay', prefix, re.I):
            continue
        if re.search(r'bonus|equity|stipend|allowance|reimbursement|grant|commission', prefix, re.I):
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

    unique_salaries, seen_salaries = [], set()
    for salary in salaries:
        key = tuple(salary.get(field) for field in ('min', 'max', 'currency', 'interval', 'kind', 'source'))
        if key not in seen_salaries:
            seen_salaries.add(key)
            unique_salaries.append(salary)
    entry, starts = classify(text)
    return {'entry_level': entry, 'start_dates': starts, 'requirements': screen(text),
            'salary': {'ranges': unique_salaries, 'evidence': list(dict.fromkeys(salary_evidence))[:8]},
            'sponsorship': {'status': status, 'evidence': evidence[:8]},
            'opt': {'mentioned': _mentions_training(text),
                    'status': 'unknown'}, 'source_url': url,
            'description_available': bool(text),
            'description_excerpt': flat_text[:1200] if flat_text else ''}
