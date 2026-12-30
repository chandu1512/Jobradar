"""Automated parser quality evaluation benchmark for JobRadar.

Measures exact-match accuracy and latency across salary, sponsorship/OPT,
entry-level/start-dates, requirements, location, and role category classifiers.
Writes results to evals/latest_results.json.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.categories import classify as classify_category  # noqa: E402
from app.entry_level import classify as classify_entry  # noqa: E402
from app.location import parse as parse_location  # noqa: E402
from app.requirements import screen as screen_requirements  # noqa: E402
from app.signals import enrich  # noqa: E402

FIXTURE_RECIDIVIZ = (ROOT / 'tests' / 'fixtures' / 'recidiviz_compensation.html').read_text(encoding='utf-8')


def _first_salary(raw):
    return (enrich(raw, 'https://x')['salary']['ranges'] or [{}])[0]


def _sal_key(r):
    return (r.get('min'), r.get('max'), r.get('currency'), r.get('interval'))


def _visa_status(text):
    return enrich({'content': text}, 'https://x')['sponsorship']['status']


def _req_types(text):
    return {f['type'] for f in screen_requirements(text)['findings']}


def _req_quals(text, kind):
    return [f['qualification'] for f in screen_requirements(text)['findings'] if f['type'] == kind]


def build_cases():
    return [
        # --- Salary extraction (9 cases) ---
        {
            'id': 'sal_01', 'category': 'Salary Parsing', 'label': 'Structured Ashby annual range',
            'run': lambda: _first_salary({'compensation': {'summaryComponents': [
                {'compensationType': 'Salary', 'minValue': 120000, 'maxValue': 160000,
                 'currencyCode': 'USD', 'interval': '1 YEAR'}]}}),
            'expect': lambda r: _sal_key(r) == (120000, 160000, 'USD', 'year'),
            'detail': 'Expected 120000-160000 USD/year',
        },
        {
            'id': 'sal_02', 'category': 'Salary Parsing', 'label': 'Shorthand $80-$120k inherits k multiplier',
            'run': lambda: _first_salary({'content': 'Base salary range: $80 - $120k per year in the United States.'}),
            'expect': lambda r: _sal_key(r) == (80000.0, 120000.0, 'USD', 'year'),
            'detail': 'Expected 80000-120000 USD/year',
        },
        {
            'id': 'sal_03', 'category': 'Salary Parsing', 'label': 'Hourly range normalized to hour',
            'run': lambda: _first_salary({'content': 'Hourly pay range is $28 - $36/hr USD.'}),
            'expect': lambda r: _sal_key(r) == (28.0, 36.0, 'USD', 'hour'),
            'detail': 'Expected 28-36 USD/hour',
        },
        {
            'id': 'sal_04', 'category': 'Salary Parsing', 'label': 'Fixed salary with period',
            'run': lambda: _first_salary({'content': 'Annual salary is $95,000 per year.'}),
            'expect': lambda r: (r.get('min'), r.get('max'), r.get('kind'), r.get('interval'))
            == (95000.0, 95000.0, 'fixed', 'year'),
            'detail': 'Expected fixed 95000/year',
        },
        {
            'id': 'sal_05', 'category': 'Salary Parsing', 'label': 'Unknown currency/period stays null',
            'run': lambda: _first_salary({'content': 'Pay $100,000 - $130,000.'}),
            'expect': lambda r: r.get('currency') is None and r.get('interval') is None,
            'detail': 'Expected currency=None, interval=None',
        },
        {
            'id': 'sal_06', 'category': 'Salary Parsing', 'label': 'Signing bonus excluded from base pay',
            'run': lambda: enrich({'content': 'Salary includes a signing bonus of $15,000.'}, 'https://x')['salary']['ranges'],
            'expect': lambda r: r == [],
            'detail': 'Expected empty ranges',
        },
        {
            'id': 'sal_07', 'category': 'Salary Parsing', 'label': 'Bonus in prior sentence does not hide base salary',
            'run': lambda: _first_salary({'content': 'Great annual bonus program. Base salary: $110,000 per year.'}),
            'expect': lambda r: (r.get('min'), r.get('kind'), r.get('interval')) == (110000.0, 'fixed', 'year'),
            'detail': 'Expected fixed 110000/year',
        },
        {
            'id': 'sal_08', 'category': 'Salary Parsing', 'label': 'Recidiviz HTML fixture fixed compensation',
            'run': lambda: _first_salary({'content': FIXTURE_RECIDIVIZ}),
            'expect': lambda r: (r.get('min'), r.get('max'), r.get('kind')) == (85000.0, 85000.0, 'fixed'),
            'detail': 'Expected fixed 85000',
        },
        {
            'id': 'sal_09', 'category': 'Salary Parsing', 'label': 'Range not duplicated as fixed',
            'run': lambda: len(
                enrich({'content': 'Annual salary $85,000 - $105,000 annually.'}, 'https://x')['salary']['ranges']
            ),
            'expect': lambda r: r == 1,
            'detail': 'Expected exactly 1 range entry',
        },

        # --- Sponsorship & OPT/CPT (9 cases) ---
        {
            'id': 'vis_01', 'category': 'Visa & OPT', 'label': 'Explicit sponsorship denial',
            'run': lambda: _visa_status('We are unable to provide visa sponsorship at this time.'),
            'expect': lambda r: r == 'not_offered',
            'detail': 'Expected not_offered',
        },
        {
            'id': 'vis_02', 'category': 'Visa & OPT', 'label': 'Contraction denial (don’t sponsor)',
            'run': lambda: _visa_status("We don't sponsor work visas for this role."),
            'expect': lambda r: r == 'not_offered',
            'detail': 'Expected not_offered',
        },
        {
            'id': 'vis_03', 'category': 'Visa & OPT', 'label': 'Explicit sponsorship offered',
            'run': lambda: _visa_status('We offer visa sponsorship for qualified candidates.'),
            'expect': lambda r: r == 'offered',
            'detail': 'Expected offered',
        },
        {
            'id': 'vis_04', 'category': 'Visa & OPT', 'label': 'We sponsor H-1B offered',
            'run': lambda: _visa_status('Yes, we sponsor H-1B transfers and new petitions.'),
            'expect': lambda r: r == 'offered',
            'detail': 'Expected offered',
        },
        {
            'id': 'vis_05', 'category': 'Visa & OPT', 'label': 'Conflicting statements flagged',
            'run': lambda: _visa_status(
                '<p>We offer visa sponsorship for full-time engineers.</p><p>We cannot sponsor interns.</p>'
            ),
            'expect': lambda r: r == 'conflicting',
            'detail': 'Expected conflicting',
        },
        {
            'id': 'vis_06', 'category': 'Visa & OPT', 'label': 'No sponsorship required is not denial',
            'run': lambda: _visa_status('No visa sponsorship is required to attend the info session.'),
            'expect': lambda r: r == 'unknown',
            'detail': 'Expected unknown (not not_offered)',
        },
        {
            'id': 'vis_07', 'category': 'Visa & OPT', 'label': 'Silent posting stays unknown',
            'run': lambda: _visa_status('Build resilient distributed systems in Go.'),
            'expect': lambda r: r == 'unknown',
            'detail': 'Expected unknown',
        },
        {
            'id': 'vis_08', 'category': 'Visa & OPT', 'label': 'Lowercase opt-in/opt-out does not false-flag OPT',
            'run': lambda: enrich(
                {'content': 'Users can opt-in or opt out of notifications at any time.'}, 'https://x'
            )['opt']['mentioned'],
            'expect': lambda r: r is False,
            'detail': 'Expected opt.mentioned=False',
        },
        {
            'id': 'vis_09', 'category': 'Visa & OPT', 'label': 'Uppercase OPT and spelled-out training detected',
            'run': lambda: (
                enrich({'content': 'OPT candidates are welcome to apply.'}, 'https://x')['opt']['mentioned'],
                enrich({'content': 'Optional practical training eligible.'}, 'https://x')['opt']['mentioned'],
            ),
            'expect': lambda r: r == (True, True),
            'detail': 'Expected both True',
        },

        # --- Entry-Level & Start Dates (7 cases) ---
        {
            'id': 'ent_01', 'category': 'Entry-Level & Dates', 'label': '0 to 2 years detected as entry evidence',
            'run': lambda: classify_entry('Requires 0 to 2 years of professional experience.')[0]['status'],
            'expect': lambda r: r == 'entry_evidence',
            'detail': 'Expected entry_evidence',
        },
        {
            'id': 'ent_02', 'category': 'Entry-Level & Dates', 'label': '1+ years detected as entry evidence',
            'run': lambda: classify_entry('1+ years of software engineering experience.')[0]['status'],
            'expect': lambda r: r == 'entry_evidence',
            'detail': 'Expected entry_evidence',
        },
        {
            'id': 'ent_03', 'category': 'Entry-Level & Dates', 'label': 'Up to 2 years detected as entry evidence',
            'run': lambda: classify_entry('Up to 2 years of relevant experience.')[0]['status'],
            'expect': lambda r: r == 'entry_evidence',
            'detail': 'Expected entry_evidence',
        },
        {
            'id': 'ent_04', 'category': 'Entry-Level & Dates', 'label': 'Conflicting new grad + 5 years flags review',
            'run': lambda: classify_entry(
                'Recent graduates welcome.\nRequires 5 years of professional experience.'
            )[0]['status'],
            'expect': lambda r: r == 'review_required',
            'detail': 'Expected review_required',
        },
        {
            'id': 'ent_05', 'category': 'Entry-Level & Dates', 'label': 'Preferred 5 years does not contradict entry',
            'run': lambda: classify_entry('New grads welcome. 5 years experience preferred.')[0]['status'],
            'expect': lambda r: r == 'entry_evidence',
            'detail': 'Expected entry_evidence',
        },
        {
            'id': 'ent_06', 'category': 'Entry-Level & Dates', 'label': 'Start date distinguished from graduation',
            'run': lambda: classify_entry('Graduation May 2027. Start date: June 2027.')[1],
            'expect': lambda r: len(r) == 1 and r[0]['date'] == '2027-06-01' and r[0]['precision'] == 'month',
            'detail': 'Expected single 2027-06-01 month precision',
        },
        {
            'id': 'ent_07', 'category': 'Entry-Level & Dates', 'label': 'Invalid calendar date ignored',
            'run': lambda: classify_entry('Start date: February 31, 2027.')[1],
            'expect': lambda r: r == [],
            'detail': 'Expected empty start_dates',
        },

        # --- Requirement Screening (6 cases) ---
        {
            'id': 'req_01', 'category': 'Requirements', 'label': 'ITAR flagged as work_authorization',
            'run': lambda: _req_types('Must meet ITAR export control requirements.'),
            'expect': lambda r: 'work_authorization' in r,
            'detail': 'Expected work_authorization',
        },
        {
            'id': 'req_02', 'category': 'Requirements', 'label': 'PhD alternative marked alternative',
            'run': lambda: _req_quals('PhD or MS with equivalent experience.', 'doctoral_degree'),
            'expect': lambda r: r == ['alternative'],
            'detail': 'Expected alternative',
        },
        {
            'id': 'req_03', 'category': 'Requirements', 'label': 'Preferred PhD marked preferred',
            'run': lambda: _req_quals('PhD in ML is preferred.', 'doctoral_degree'),
            'expect': lambda r: r == ['preferred'],
            'detail': 'Expected preferred',
        },
        {
            'id': 'req_04', 'category': 'Requirements', 'label': 'Active enrollment detected',
            'run': lambda: _req_types('Must be currently enrolled in a Bachelor degree program.'),
            'expect': lambda r: 'enrollment' in r,
            'detail': 'Expected enrollment',
        },
        {
            'id': 'req_05', 'category': 'Requirements', 'label': 'Graduation window detected',
            'run': lambda: _req_types('Graduating between December 2026 and June 2027.'),
            'expect': lambda r: 'graduation_window' in r,
            'detail': 'Expected graduation_window',
        },
        {
            'id': 'req_06', 'category': 'Requirements', 'label': 'Neutral text stays unknown',
            'run': lambda: screen_requirements('Collaborate with designers to ship products.')['status'],
            'expect': lambda r: r == 'unknown',
            'detail': 'Expected unknown',
        },

        # --- Location Normalization (6 cases) ---
        {
            'id': 'loc_01', 'category': 'Location', 'label': 'San Francisco, CA parsed as US CA',
            'run': lambda: parse_location('San Francisco, CA'),
            'expect': lambda r: r == {'is_us': True, 'states': ['CA'], 'remote': False},
            'detail': 'Expected is_us=True, CA, remote=False',
        },
        {
            'id': 'loc_02', 'category': 'Location', 'label': 'Washington, DC not confused with WA state',
            'run': lambda: parse_location('Washington, DC'),
            'expect': lambda r: r == {'is_us': True, 'states': ['DC'], 'remote': False},
            'detail': 'Expected DC only',
        },
        {
            'id': 'loc_03', 'category': 'Location', 'label': 'Remote US sets remote=True',
            'run': lambda: parse_location('Remote - United States'),
            'expect': lambda r: r == {'is_us': True, 'states': [], 'remote': True},
            'detail': 'Expected is_us=True, remote=True',
        },
        {
            'id': 'loc_04', 'category': 'Location', 'label': 'London, UK classified foreign',
            'run': lambda: parse_location('London, UK'),
            'expect': lambda r: r['is_us'] is False and r['states'] == [],
            'detail': 'Expected is_us=False',
        },
        {
            'id': 'loc_05', 'category': 'Location', 'label': 'Toronto, ON, CA not confused with California',
            'run': lambda: parse_location('Toronto, ON, CA'),
            'expect': lambda r: r['is_us'] is False and r['states'] == [],
            'detail': 'Expected is_us=False, no CA',
        },
        {
            'id': 'loc_06', 'category': 'Location', 'label': 'Bare Remote stays is_us=None',
            'run': lambda: parse_location('Remote'),
            'expect': lambda r: r == {'is_us': None, 'states': [], 'remote': True},
            'detail': 'Expected is_us=None, remote=True',
        },

        # --- Role Categories (6 cases) ---
        {
            'id': 'cat_01', 'category': 'Categories', 'label': 'AI Platform SWE gets multi-label',
            'run': lambda: set(classify_category('Software Engineer, AI Platform')),
            'expect': lambda r: r == {'software', 'ai_ml'},
            'detail': 'Expected software + ai_ml',
        },
        {
            'id': 'cat_02', 'category': 'Categories', 'label': 'Data Analyst matched cleanly',
            'run': lambda: set(classify_category('Business Intelligence Data Analyst')),
            'expect': lambda r: r == {'data_analysis'},
            'detail': 'Expected data_analysis',
        },
        {
            'id': 'cat_03', 'category': 'Categories', 'label': 'Data Engineer matched cleanly',
            'run': lambda: set(classify_category('Data Engineer, Analytics Platform')),
            'expect': lambda r: 'data_engineering' in r,
            'detail': 'Expected data_engineering',
        },
        {
            'id': 'cat_04', 'category': 'Categories', 'label': 'SRE mapped to devops_cloud',
            'run': lambda: set(classify_category('Site Reliability Engineer')),
            'expect': lambda r: r == {'devops_cloud'},
            'detail': 'Expected devops_cloud',
        },
        {
            'id': 'cat_05', 'category': 'Categories', 'label': 'Security Engineer matched',
            'run': lambda: set(classify_category('Application Security Engineer')),
            'expect': lambda r: r == {'security'},
            'detail': 'Expected security',
        },
        {
            'id': 'cat_06', 'category': 'Categories', 'label': 'Email word does not trigger ai_ml',
            'run': lambda: set(classify_category('Email Campaign Specialist')),
            'expect': lambda r: r == set(),
            'detail': 'Expected empty set',
        },
    ]


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def run_benchmark(output_path: Path | None = None) -> dict:
    cases = build_cases()
    results = []
    latencies = []
    by_cat: dict[str, dict] = {}

    for case in cases:
        t0 = time.perf_counter()
        actual = case['run']()
        passed = bool(case['expect'](actual))
        ms = round((time.perf_counter() - t0) * 1000, 3)
        latencies.append(ms)
        results.append({
            'id': case['id'],
            'category': case['category'],
            'label': case['label'],
            'passed': passed,
            'latency_ms': ms,
            'detail': case['detail'],
        })
        cat = by_cat.setdefault(
            case['category'],
            {'category': case['category'], 'cases': 0, 'passed': 0, 'latencies': []},
        )
        cat['cases'] += 1
        cat['passed'] += 1 if passed else 0
        cat['latencies'].append(ms)

    passed_total = sum(1 for r in results if r['passed'])
    total = len(results)
    accuracy = round(passed_total / total, 4) if total else 0.0

    cat_summary = [
        {
            'category': c['category'],
            'cases': c['cases'],
            'passed': c['passed'],
            'accuracy': round(c['passed'] / c['cases'], 4),
            'avg_latency_ms': round(sum(c['latencies']) / c['cases'], 3),
        }
        for c in by_cat.values()
    ]

    report = {
        'run_at': datetime.now(UTC).isoformat(),
        'total_cases': total,
        'engine': 'Rule-based Evidence Extraction (Salary, Visa/OPT, Entry-Level, Requirements, Location, Categories)',
        'metrics': {
            'accuracy': accuracy,
            'passed': passed_total,
            'failed': total - passed_total,
            'latency_p50_ms': percentile(latencies, 50),
            'latency_p95_ms': percentile(latencies, 95),
        },
        'by_category': cat_summary,
        'cases': results,
    }

    target = output_path or (ROOT / 'evals' / 'latest_results.json')
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return report


def main():
    report = run_benchmark()
    m = report['metrics']
    print(f"JobRadar Eval Benchmark: {m['passed']}/{report['total_cases']} passed "
          f"({m['accuracy'] * 100:.1f}%) | p50={m['latency_p50_ms']}ms p95={m['latency_p95_ms']}ms")
    for c in report['by_category']:
        print(f"  - {c['category']:<22} {c['passed']}/{c['cases']} ({c['accuracy'] * 100:.0f}%)")
    if m['failed']:
        for r in report['cases']:
            if not r['passed']:
                print(f"  FAIL {r['id']}: {r['label']} ({r['detail']})")
        sys.exit(1)


if __name__ == '__main__':
    main()
