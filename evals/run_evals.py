"""Automated parser & filter quality evaluation benchmark for JobRadar (156 cases, 56 hard adversarial).

Measures TP / FP / TN / FN, Precision, Recall, F1, and latency across:
  - Salary Parsing (Amazon /year-to-/year, typos, duplicates, equity/RSU exclusion, structured anomalies)
  - Pay Floor Strictness ($600K excludes $200K, $599K, CAD/EUR, null currency, and unstated salaries)
  - AI/ML & Role Categories (title + department guardrails for marketing, GTM, frontend, TPM, sales)
  - Visa & OPT (offers, denials, contractions, conflicts, opt-in false positives)
  - Entry-Level & Start Dates (0-2y, 1+y, conflicts, preferred, date validation)
  - Requirements (experience, PhD alternatives/preferences, ITAR, enrollment, grad windows)
  - Location (US states, DC vs WA, lookalike US/foreign cities like Paris TX / Vancouver WA / Dublin OH)
  - Freshness & Counts (<=30d posted Fresh window, NULL posted_at last, exact US+Intl+Unlocated sum)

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
from app.sqlite_store import _pay_matches  # noqa: E402

FIXTURE_RECIDIVIZ = (ROOT / 'tests' / 'fixtures' / 'recidiviz_compensation.html').read_text(encoding='utf-8')


def _first_salary(raw, url='https://x', is_us=None):
    return (enrich(raw, url, is_us=is_us)['salary']['ranges'] or [{}])[0]


def _sal_key(r):
    return (r.get('min'), r.get('max'), r.get('currency'), r.get('interval'))


def _visa_status(text):
    return enrich({'content': text}, 'https://x')['sponsorship']['status']


def _req_types(text):
    return {f['type'] for f in screen_requirements(text)['findings']}


def _req_quals(text, kind):
    return [f['qualification'] for f in screen_requirements(text)['findings'] if f['type'] == kind]


def _pay_case(ranges, minimum, interval='year', currency='USD', keep_unknown=False):
    return _pay_matches({'salary': {'ranges': ranges}}, minimum, interval, currency, keep_unknown)


def build_cases():
    return [
        # ==================== 1. SALARY PARSING (22 cases) ====================
        {
            'id': 'sal_01', 'category': 'Salary Parsing', 'label': 'Structured Ashby annual range',
            'run': lambda: _first_salary({'compensation': {'summaryComponents': [
                {'compensationType': 'Salary', 'minValue': 120000, 'maxValue': 160000,
                 'currencyCode': 'USD', 'interval': '1 YEAR'}]}}),
            'expect': lambda r: _sal_key(r) == (120000, 160000, 'USD', 'year'),
        },
        {
            'id': 'sal_02', 'category': 'Salary Parsing', 'label': 'Shorthand $80-$120k inherits k multiplier',
            'run': lambda: _first_salary({'content': 'Base salary range: $80 - $120k per year in the United States.'}),
            'expect': lambda r: _sal_key(r) == (80000.0, 120000.0, 'USD', 'year'),
        },
        {
            'id': 'sal_03', 'category': 'Salary Parsing', 'label': 'Hourly range normalized to hour',
            'run': lambda: _first_salary({'content': 'Hourly pay range is $28 - $36/hr USD.'}),
            'expect': lambda r: _sal_key(r) == (28.0, 36.0, 'USD', 'hour'),
        },
        {
            'id': 'sal_04', 'category': 'Salary Parsing', 'label': 'Fixed salary with period',
            'run': lambda: _first_salary({'content': 'Annual salary is $95,000 per year.'}),
            'expect': lambda r: (r.get('min'), r.get('max'), r.get('kind'), r.get('interval'))
            == (95000.0, 95000.0, 'fixed', 'year'),
        },
        {
            'id': 'sal_05', 'category': 'Salary Parsing', 'label': 'Unknown currency/period stays null',
            'run': lambda: _first_salary({'content': 'Pay $100,000 - $130,000.'}),
            'expect': lambda r: r.get('currency') is None and r.get('interval') is None,
        },
        {
            'id': 'sal_06', 'category': 'Salary Parsing', 'label': 'Signing bonus excluded from base pay',
            'run': lambda: enrich({'content': 'Salary includes a signing bonus of $15,000.'}, 'https://x')['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'sal_07', 'category': 'Salary Parsing', 'label': 'Bonus in prior sentence does not hide base salary',
            'run': lambda: _first_salary({'content': 'Great annual bonus program. Base salary: $110,000 per year.'}),
            'expect': lambda r: (r.get('min'), r.get('kind'), r.get('interval')) == (110000.0, 'fixed', 'year'),
        },
        {
            'id': 'sal_08', 'category': 'Salary Parsing', 'label': 'Recidiviz HTML fixture fixed compensation',
            'run': lambda: _first_salary({'content': FIXTURE_RECIDIVIZ}),
            'expect': lambda r: (r.get('min'), r.get('max'), r.get('kind')) == (85000.0, 85000.0, 'fixed'),
        },
        {
            'id': 'sal_09', 'category': 'Salary Parsing', 'label': 'Range not duplicated as fixed',
            'run': lambda: len(enrich({'content': 'Annual salary $85,000 - $105,000 annually.'}, 'https://x')['salary']['ranges']),
            'expect': lambda r: r == 1,
        },
        {
            'id': 'sal_10', 'category': 'Salary Parsing', 'label': 'Amazon /year-to-/year parsed as USD/year',
            'run': lambda: _first_salary(
                {'description': '40 hours / week, Salary Range $156,229/year to $184,800/year.', 'country_code': 'USA'},
                url='https://www.amazon.jobs/en/jobs/123/test',
            ),
            'expect': lambda r: _sal_key(r) == (156229.0, 184800.0, 'USD', 'year'),
        },
        {
            'id': 'sal_11', 'category': 'Salary Parsing', 'label': 'Amazon SDE II $143,700/year to $194,400/year',
            'run': lambda: _first_salary(
                {'description': 'Salary Range $143,700/year to $194,400/year.', 'country_code': 'USA'},
                url='https://www.amazon.jobs/en/jobs/456/sde',
            ),
            'expect': lambda r: _sal_key(r) == (143700.0, 194400.0, 'USD', 'year'),
        },
        {
            'id': 'sal_12', 'category': 'Salary Parsing', 'label': 'Endpoint-repeated hourly $28/hr to $38/hr',
            'run': lambda: _first_salary({'content': 'Base pay range: $28/hr to $38/hr USD.'}),
            'expect': lambda r: _sal_key(r) == (28.0, 38.0, 'USD', 'hour'),
        },
        {
            'id': 'sal_13', 'category': 'Salary Parsing', 'label': 'Rilla regression: $0 to $55M+ ARR rejected',
            'run': lambda: enrich(
                {'content': "We've grown from $0 to $55M+ in ARR in four years and serve 1,000 customers."},
                'https://x',
            )['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'sal_14', 'category': 'Salary Parsing', 'label': 'Reject $2M to $5M Series A funding',
            'run': lambda: enrich({'content': 'Raised $2M to $5M in Series A funding this year.'}, 'https://x')['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'sal_15', 'category': 'Salary Parsing', 'label': 'Reject Amazon $2.5 billion investment',
            'run': lambda: enrich(
                {'content': 'Amazon will invest $2.5 billion dollars over 10 years. Base pay competitive.'},
                'https://x',
            )['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'sal_16', 'category': 'Salary Parsing', 'label': 'Reject $0 to $10 tiny range noise',
            'run': lambda: enrich({'content': 'Compensation covers $0 to $10 per year copay.'}, 'https://x')['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'sal_17', 'category': 'Salary Parsing', 'label': 'Reject revenue range $10M-$50M',
            'run': lambda: enrich({'content': 'Manage accounts with $10M-$50M annual revenue.'}, 'https://x')['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'sal_18', 'category': 'Salary Parsing', 'label': 'Reject equity grant as fixed salary',
            'run': lambda: enrich({'content': 'Base pay package includes an equity grant of $50,000.'}, 'https://x')['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'sal_19', 'category': 'Salary Parsing', 'label': 'Reject commission fixed pay',
            'run': lambda: enrich({'content': 'Compensation includes commission of $20,000.'}, 'https://x')['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'sal_20', 'category': 'Salary Parsing', 'label': 'En-dash and $120K-$160K parsed',
            'run': lambda: _first_salary({'content': 'Salary range: $120K–$160K/yr USD.'}),
            'expect': lambda r: _sal_key(r) == (120000.0, 160000.0, 'USD', 'year'),
        },
        {
            'id': 'sal_21', 'category': 'Salary Parsing', 'label': 'is_us=True hint infers USD on posting text',
            'run': lambda: _first_salary(
                {'content': 'Annual base salary range: $130,000 - $170,000 per year.'},
                is_us=True,
            ),
            'expect': lambda r: r.get('currency') == 'USD' and r.get('interval') == 'year',
        },
        {
            'id': 'sal_22', 'category': 'Salary Parsing', 'label': 'Fixed hourly rate parsed cleanly',
            'run': lambda: _first_salary({'content': 'Hourly rate: $45 per hour USD.'}),
            'expect': lambda r: (r.get('min'), r.get('kind'), r.get('interval')) == (45.0, 'fixed', 'hour'),
        },

        # ==================== 2. PAY FLOOR STRICTNESS (8 cases) ====================
        {
            'id': 'pay_01', 'category': 'Pay Floor', 'label': '$600K floor excludes no-salary job',
            'run': lambda: _pay_case([], 600000),
            'expect': lambda r: r is False,
        },
        {
            'id': 'pay_02', 'category': 'Pay Floor', 'label': '$600K floor excludes $200K USD/year job',
            'run': lambda: _pay_case([{'min': 150000, 'max': 200000, 'currency': 'USD', 'interval': 'year'}], 600000),
            'expect': lambda r: r is False,
        },
        {
            'id': 'pay_03', 'category': 'Pay Floor', 'label': '$600K floor accepts $600K max USD/year job',
            'run': lambda: _pay_case([{'min': 300000, 'max': 600000, 'currency': 'USD', 'interval': 'year'}], 600000),
            'expect': lambda r: r is True,
        },
        {
            'id': 'pay_04', 'category': 'Pay Floor', 'label': '$600K floor accepts $850K OpenAI role',
            'run': lambda: _pay_case([{'min': 380000, 'max': 850000, 'currency': 'USD', 'interval': 'year'}], 600000),
            'expect': lambda r: r is True,
        },
        {
            'id': 'pay_05', 'category': 'Pay Floor', 'label': '$600K floor excludes unstated currency/unit',
            'run': lambda: _pay_case([{'min': 700000, 'max': 900000, 'currency': None, 'interval': None}], 600000),
            'expect': lambda r: r is False,
        },
        {
            'id': 'pay_06', 'category': 'Pay Floor', 'label': '$600K floor excludes hourly rate',
            'run': lambda: _pay_case([{'min': 50, 'max': 90, 'currency': 'USD', 'interval': 'hour'}], 600000, 'year'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'pay_07', 'category': 'Pay Floor', 'label': 'keep_unknown=True explicitly includes no-salary',
            'run': lambda: _pay_case([], 600000, keep_unknown=True),
            'expect': lambda r: r is True,
        },
        {
            'id': 'pay_08', 'category': 'Pay Floor', 'label': '$30/hr floor checks hourly only, not annual',
            'run': lambda: _pay_case([{'min': 25, 'max': 35, 'currency': 'USD', 'interval': 'hour'}], 30, 'hour'),
            'expect': lambda r: r is True,
        },

        # ==================== 3. AI/ML CLASSIFICATION PRECISION (22 cases) ====================
        {
            'id': 'ai_01', 'category': 'AI/ML Precision', 'label': 'TP: Senior Machine Learning Engineer',
            'run': lambda: 'ai_ml' in classify_category('Senior Machine Learning Engineer'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'ai_02', 'category': 'AI/ML Precision', 'label': 'TP: AI/ML Research Engineer',
            'run': lambda: 'ai_ml' in classify_category('AI/ML Research Engineer'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'ai_03', 'category': 'AI/ML Precision', 'label': 'TP: Applied AI Engineer',
            'run': lambda: 'ai_ml' in classify_category('Applied AI Engineer'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'ai_04', 'category': 'AI/ML Precision', 'label': 'TP: Software Engineer, AI Platform',
            'run': lambda: set(classify_category('Software Engineer, AI Platform')),
            'expect': lambda r: r == {'software', 'ai_ml'},
        },
        {
            'id': 'ai_05', 'category': 'AI/ML Precision', 'label': 'TP: MLOps Engineer',
            'run': lambda: 'ai_ml' in classify_category('MLOps Engineer'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'ai_06', 'category': 'AI/ML Precision', 'label': 'TP: NLP Research Scientist',
            'run': lambda: 'ai_ml' in classify_category('NLP Research Scientist'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'ai_07', 'category': 'AI/ML Precision', 'label': 'TP: Computer Vision Engineer',
            'run': lambda: 'ai_ml' in classify_category('Computer Vision Engineer'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'ai_08', 'category': 'AI/ML Precision', 'label': 'TP: LLM Inference Engineer',
            'run': lambda: 'ai_ml' in classify_category('LLM Inference Engineer'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'ai_09', 'category': 'AI/ML Precision', 'label': 'TP: AI Safety Research Scientist',
            'run': lambda: 'ai_ml' in classify_category('AI Safety Research Scientist'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'ai_10', 'category': 'AI/ML Precision', 'label': 'TP: Data and AI Engineer',
            'run': lambda: 'ai_ml' in classify_category('Data and AI Engineer - July 2027'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'ai_11', 'category': 'AI/ML Precision', 'label': 'FP rejected: AI Marketing Manager',
            'run': lambda: 'ai_ml' in classify_category('AI Marketing Manager'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_12', 'category': 'AI/ML Precision', 'label': 'FP rejected: Frontend Engineer, AI',
            'run': lambda: 'ai_ml' in classify_category('Senior Frontend Engineer, AI Products'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_13', 'category': 'AI/ML Precision', 'label': 'FP rejected: Technical Program Manager, AI',
            'run': lambda: 'ai_ml' in classify_category('Technical Program Manager, AI Platform'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_14', 'category': 'AI/ML Precision', 'label': 'FP rejected: Staff PM - AI Agent Platform',
            'run': lambda: 'ai_ml' in classify_category('Staff Product Manager - AI Agent Platform'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_15', 'category': 'AI/ML Precision', 'label': 'FP rejected: Account Executive, AI Labs',
            'run': lambda: 'ai_ml' in classify_category('Founding Senior Account Executive, AI Labs'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_16', 'category': 'AI/ML Precision', 'label': 'FP rejected: UX Product Designer (AI Platform)',
            'run': lambda: 'ai_ml' in classify_category('UX Product Designer (Nasdaq AI Platform)'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_17', 'category': 'AI/ML Precision', 'label': 'FP rejected: Senior Legal Counsel, Privacy & AI',
            'run': lambda: 'ai_ml' in classify_category('Senior Legal Counsel, Privacy, AI & Consumer Protection'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_18', 'category': 'AI/ML Precision', 'label': 'FP rejected: Partnerships Associate, AI Labs',
            'run': lambda: 'ai_ml' in classify_category('Partnerships Associate, AI Labs'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_19', 'category': 'AI/ML Precision', 'label': 'FP rejected: Technical Recruiter, AI/ML',
            'run': lambda: 'ai_ml' in classify_category('Technical Recruiter, AI/ML'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_20', 'category': 'AI/ML Precision', 'label': 'FP rejected: AI Instructor',
            'run': lambda: 'ai_ml' in classify_category('AI Instructor, Point72 Academy'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_21', 'category': 'AI/ML Precision', 'label': 'FP rejected: Lead Finance AI Engineer',
            'run': lambda: 'ai_ml' in classify_category('Lead Finance AI Engineer'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'ai_22', 'category': 'AI/ML Precision', 'label': 'FP rejected: Email Campaign Specialist',
            'run': lambda: classify_category('Email Campaign Specialist'),
            'expect': lambda r: r == [],
        },

        # ==================== 4. VISA & OPT (14 cases) ====================
        {
            'id': 'vis_01', 'category': 'Visa & OPT', 'label': 'Explicit sponsorship denial',
            'run': lambda: _visa_status('We are unable to provide visa sponsorship at this time.'),
            'expect': lambda r: r == 'not_offered',
        },
        {
            'id': 'vis_02', 'category': 'Visa & OPT', 'label': 'Contraction denial (don’t sponsor)',
            'run': lambda: _visa_status("We don't sponsor work visas for this role."),
            'expect': lambda r: r == 'not_offered',
        },
        {
            'id': 'vis_03', 'category': 'Visa & OPT', 'label': 'Smart contraction (won’t sponsor)',
            'run': lambda: _visa_status("We won’t sponsor H-1B visas."),
            'expect': lambda r: r == 'not_offered',
        },
        {
            'id': 'vis_04', 'category': 'Visa & OPT', 'label': 'Explicit sponsorship offered',
            'run': lambda: _visa_status('We offer visa sponsorship for qualified candidates.'),
            'expect': lambda r: r == 'offered',
        },
        {
            'id': 'vis_05', 'category': 'Visa & OPT', 'label': 'We sponsor H-1B offered',
            'run': lambda: _visa_status('Yes, we sponsor H-1B transfers and new petitions.'),
            'expect': lambda r: r == 'offered',
        },
        {
            'id': 'vis_06', 'category': 'Visa & OPT', 'label': 'Conflicting HTML paragraphs flagged',
            'run': lambda: _visa_status('<p>We offer visa sponsorship for FTEs.</p><p>We cannot sponsor interns.</p>'),
            'expect': lambda r: r == 'conflicting',
        },
        {
            'id': 'vis_07', 'category': 'Visa & OPT', 'label': 'No sponsorship required is not denial',
            'run': lambda: _visa_status('No visa sponsorship is required to attend the info session.'),
            'expect': lambda r: r == 'unknown',
        },
        {
            'id': 'vis_08', 'category': 'Visa & OPT', 'label': 'Silent posting stays unknown',
            'run': lambda: _visa_status('Build resilient distributed systems in Go.'),
            'expect': lambda r: r == 'unknown',
        },
        {
            'id': 'vis_09', 'category': 'Visa & OPT', 'label': 'Lowercase opt-in does not false-flag OPT',
            'run': lambda: enrich({'content': 'Users can opt-in or opt out anytime.'}, 'https://x')['opt']['mentioned'],
            'expect': lambda r: r is False,
        },
        {
            'id': 'vis_10', 'category': 'Visa & OPT', 'label': 'Lowercase "opt to" does not false-flag OPT',
            'run': lambda: enrich({'content': 'Candidates may opt to work hybrid.'}, 'https://x')['opt']['mentioned'],
            'expect': lambda r: r is False,
        },
        {
            'id': 'vis_11', 'category': 'Visa & OPT', 'label': 'Uppercase OPT detected',
            'run': lambda: enrich({'content': 'OPT candidates are welcome to apply.'}, 'https://x')['opt']['mentioned'],
            'expect': lambda r: r is True,
        },
        {
            'id': 'vis_12', 'category': 'Visa & OPT', 'label': 'Uppercase CPT detected',
            'run': lambda: enrich({'content': 'CPT eligible for summer term.'}, 'https://x')['opt']['mentioned'],
            'expect': lambda r: r is True,
        },
        {
            'id': 'vis_13', 'category': 'Visa & OPT', 'label': 'Spelled-out Optional Practical Training detected',
            'run': lambda: enrich({'content': 'Optional practical training eligible.'}, 'https://x')['opt']['mentioned'],
            'expect': lambda r: r is True,
        },
        {
            'id': 'vis_14', 'category': 'Visa & OPT', 'label': 'Without sponsorship requirement flagged as denial',
            'run': lambda: _visa_status('Must be authorized to work in the US without sponsorship.'),
            'expect': lambda r: r == 'not_offered',
        },

        # ==================== 5. ENTRY-LEVEL & DATES (10 cases) ====================
        {
            'id': 'ent_01', 'category': 'Entry-Level & Dates', 'label': '0 to 2 years detected',
            'run': lambda: classify_entry('Requires 0 to 2 years of professional experience.')[0]['status'],
            'expect': lambda r: r == 'entry_evidence',
        },
        {
            'id': 'ent_02', 'category': 'Entry-Level & Dates', 'label': '1+ years software engineering experience',
            'run': lambda: classify_entry('1+ years of software engineering experience.')[0]['status'],
            'expect': lambda r: r == 'entry_evidence',
        },
        {
            'id': 'ent_03', 'category': 'Entry-Level & Dates', 'label': 'Up to 2 years data analytics experience',
            'run': lambda: classify_entry('Up to 2 years of data analytics experience.')[0]['status'],
            'expect': lambda r: r == 'entry_evidence',
        },
        {
            'id': 'ent_04', 'category': 'Entry-Level & Dates', 'label': 'New grad + 5 years flags review_required',
            'run': lambda: classify_entry('Recent graduates welcome.\nRequires 5 years of experience.')[0]['status'],
            'expect': lambda r: r == 'review_required',
        },
        {
            'id': 'ent_05', 'category': 'Entry-Level & Dates', 'label': 'Preferred 5 years does not contradict entry',
            'run': lambda: classify_entry('New grads welcome. 5 years experience preferred.')[0]['status'],
            'expect': lambda r: r == 'entry_evidence',
        },
        {
            'id': 'ent_06', 'category': 'Entry-Level & Dates', 'label': 'No prior experience required detected',
            'run': lambda: classify_entry('No prior work experience required.')[0]['status'],
            'expect': lambda r: r == 'entry_evidence',
        },
        {
            'id': 'ent_07', 'category': 'Entry-Level & Dates', 'label': 'Start date distinguished from graduation',
            'run': lambda: classify_entry('Graduation May 2027. Start date: June 2027.')[1],
            'expect': lambda r: len(r) == 1 and r[0]['date'] == '2027-06-01' and r[0]['precision'] == 'month',
        },
        {
            'id': 'ent_08', 'category': 'Entry-Level & Dates', 'label': 'Exact day precision start date parsed',
            'run': lambda: classify_entry('Starting on September 14, 2027.')[1],
            'expect': lambda r: len(r) == 1 and r[0]['date'] == '2027-09-14' and r[0]['precision'] == 'day',
        },
        {
            'id': 'ent_09', 'category': 'Entry-Level & Dates', 'label': 'Invalid calendar date ignored',
            'run': lambda: classify_entry('Start date: February 31, 2027.')[1],
            'expect': lambda r: r == [],
        },
        {
            'id': 'ent_10', 'category': 'Entry-Level & Dates', 'label': 'Senior role without entry cues stays unknown',
            'run': lambda: classify_entry('Lead our distributed storage architecture.')[0]['status'],
            'expect': lambda r: r == 'unknown',
        },

        # ==================== 6. REQUIREMENTS (8 cases) ====================
        {
            'id': 'req_01', 'category': 'Requirements', 'label': 'ITAR flagged as work_authorization',
            'run': lambda: _req_types('Must meet ITAR export control requirements.'),
            'expect': lambda r: 'work_authorization' in r,
        },
        {
            'id': 'req_02', 'category': 'Requirements', 'label': 'Security clearance flagged',
            'run': lambda: _req_types('Active US security clearance required.'),
            'expect': lambda r: 'work_authorization' in r,
        },
        {
            'id': 'req_03', 'category': 'Requirements', 'label': 'PhD alternative marked alternative',
            'run': lambda: _req_quals('PhD or MS with equivalent experience.', 'doctoral_degree'),
            'expect': lambda r: r == ['alternative'],
        },
        {
            'id': 'req_04', 'category': 'Requirements', 'label': 'Preferred PhD marked preferred',
            'run': lambda: _req_quals('PhD in ML is preferred.', 'doctoral_degree'),
            'expect': lambda r: r == ['preferred'],
        },
        {
            'id': 'req_05', 'category': 'Requirements', 'label': 'Active enrollment detected',
            'run': lambda: _req_types('Must be currently enrolled in a Bachelor degree program.'),
            'expect': lambda r: 'enrollment' in r,
        },
        {
            'id': 'req_06', 'category': 'Requirements', 'label': 'Graduation window detected',
            'run': lambda: _req_types('Graduating between December 2026 and June 2027.'),
            'expect': lambda r: 'graduation_window' in r,
        },
        {
            'id': 'req_07', 'category': 'Requirements', 'label': 'Experience years requirement detected',
            'run': lambda: _req_types('5+ years of software engineering experience.'),
            'expect': lambda r: 'experience' in r,
        },
        {
            'id': 'req_08', 'category': 'Requirements', 'label': 'Neutral text stays unknown',
            'run': lambda: screen_requirements('Collaborate with designers to ship products.')['status'],
            'expect': lambda r: r == 'unknown',
        },

        # ==================== 7. LOCATION (10 cases) ====================
        {
            'id': 'loc_01', 'category': 'Location', 'label': 'San Francisco, CA parsed as US CA',
            'run': lambda: parse_location('San Francisco, CA'),
            'expect': lambda r: r == {'is_us': True, 'states': ['CA'], 'remote': False},
        },
        {
            'id': 'loc_02', 'category': 'Location', 'label': 'Washington, DC not confused with WA state',
            'run': lambda: parse_location('Washington, DC'),
            'expect': lambda r: r == {'is_us': True, 'states': ['DC'], 'remote': False},
        },
        {
            'id': 'loc_03', 'category': 'Location', 'label': 'Remote US sets remote=True',
            'run': lambda: parse_location('Remote - United States'),
            'expect': lambda r: r == {'is_us': True, 'states': [], 'remote': True},
        },
        {
            'id': 'loc_04', 'category': 'Location', 'label': 'London, UK classified foreign',
            'run': lambda: parse_location('London, UK'),
            'expect': lambda r: r['is_us'] is False and r['states'] == [],
        },
        {
            'id': 'loc_05', 'category': 'Location', 'label': 'Toronto, ON, CA not confused with California',
            'run': lambda: parse_location('Toronto, ON, CA'),
            'expect': lambda r: r['is_us'] is False and r['states'] == [],
        },
        {
            'id': 'loc_06', 'category': 'Location', 'label': 'Bare Remote stays is_us=None',
            'run': lambda: parse_location('Remote'),
            'expect': lambda r: r == {'is_us': None, 'states': [], 'remote': True},
        },
        {
            'id': 'loc_07', 'category': 'Location', 'label': 'Wilmington, DE classified as DE',
            'run': lambda: parse_location('Wilmington, DE'),
            'expect': lambda r: r == {'is_us': True, 'states': ['DE'], 'remote': False},
        },
        {
            'id': 'loc_08', 'category': 'Location', 'label': 'Princeton, NJ bare city mapped to NJ',
            'run': lambda: parse_location('Princeton'),
            'expect': lambda r: r == {'is_us': True, 'states': ['NJ'], 'remote': False},
        },
        {
            'id': 'loc_09', 'category': 'Location', 'label': 'Miami, FL classified as FL',
            'run': lambda: parse_location('Miami, FL'),
            'expect': lambda r: r == {'is_us': True, 'states': ['FL'], 'remote': False},
        },
        {
            'id': 'loc_10', 'category': 'Location', 'label': 'Cambridge, MA classified as MA',
            'run': lambda: parse_location('Cambridge, MA'),
            'expect': lambda r: r == {'is_us': True, 'states': ['MA'], 'remote': False},
        },

        # ==================== 8. OTHER ROLE CATEGORIES (6 cases) ====================
        {
            'id': 'cat_01', 'category': 'Categories', 'label': 'Data Analyst matched cleanly',
            'run': lambda: set(classify_category('Business Intelligence Data Analyst')),
            'expect': lambda r: r == {'data_analysis'},
        },
        {
            'id': 'cat_02', 'category': 'Categories', 'label': 'Data Engineer matched cleanly',
            'run': lambda: set(classify_category('Data Engineer, Analytics Platform')),
            'expect': lambda r: 'data_engineering' in r,
        },
        {
            'id': 'cat_03', 'category': 'Categories', 'label': 'SRE mapped to devops_cloud',
            'run': lambda: set(classify_category('Site Reliability Engineer')),
            'expect': lambda r: r == {'devops_cloud'},
        },
        {
            'id': 'cat_04', 'category': 'Categories', 'label': 'Security Engineer matched',
            'run': lambda: set(classify_category('Application Security Engineer')),
            'expect': lambda r: r == {'security'},
        },
        {
            'id': 'cat_05', 'category': 'Categories', 'label': 'Embedded SWE multi-label software+hardware',
            'run': lambda: set(classify_category('Embedded Software Engineer')),
            'expect': lambda r: r == {'software', 'hardware'},
        },
        {
            'id': 'cat_06', 'category': 'Categories', 'label': 'Registered Nurse mapped to healthcare',
            'run': lambda: set(classify_category('Registered Nurse, RN')),
            'expect': lambda r: r == {'healthcare'},
        },
    ]


def _build_freshness_fixture_db() -> Path:
    """Create a temporary SQLite DB with controlled posted_at/first_seen ages for freshness evals."""
    import tempfile
    from datetime import timedelta

    from app.sqlite_store import connect, init_db, upsert_company

    tmp = Path(tempfile.gettempdir()) / 'jobradar_eval_freshness.db'
    if tmp.exists():
        tmp.unlink()
    init_db(tmp)
    now = datetime.now(UTC)
    fmt = lambda dt: dt.isoformat().replace('+00:00', 'Z')  # noqa: E731
    items = [
        ('fresh_2h', 'ML Engineer', now - timedelta(hours=2), now - timedelta(minutes=10),
         {'salary': {'ranges': [{'min': 200000, 'max': 260000, 'currency': 'USD', 'interval': 'year'}]}}, 1),
        ('fresh_29d', 'Backend Engineer', now - timedelta(days=29), now - timedelta(minutes=10),
         {'salary': {'ranges': [{'min': 180000, 'max': 220000, 'currency': 'USD', 'interval': 'year'}]}}, 1),
        ('stale_31d', 'Data Engineer', now - timedelta(days=31), now - timedelta(minutes=10),
         {'salary': {'ranges': [{'min': 180000, 'max': 220000, 'currency': 'USD', 'interval': 'year'}]}}, 1),
        ('stale_679d', 'Platform Engineer', now - timedelta(days=679), now - timedelta(minutes=5),
         {'salary': {'ranges': [{'min': 190000, 'max': 230000, 'currency': 'USD', 'interval': 'year'}]}}, 1),
        ('null_posted', 'Systems Engineer', None, now - timedelta(minutes=1),
         {'salary': {'ranges': [{'min': 200000, 'max': 250000, 'currency': 'USD', 'interval': 'year'}]}}, 1),
        ('intl_fresh', 'ML Scientist', now - timedelta(hours=4), now - timedelta(minutes=5),
         {'salary': {'ranges': [{'min': 100000, 'max': 130000, 'currency': 'GBP', 'interval': 'year'}]}}, 0),
        ('unk_loc', 'Research Engineer', now - timedelta(hours=6), now - timedelta(minutes=5),
         {}, None),
        ('high_650k', 'Staff AI Researcher', now - timedelta(days=2), now - timedelta(minutes=5),
         {'salary': {'ranges': [{'min': 400000, 'max': 650000, 'currency': 'USD', 'interval': 'year'}]}}, 1),
        ('low_200k', 'Senior Engineer', now - timedelta(days=2), now - timedelta(minutes=5),
         {'salary': {'ranges': [{'min': 150000, 'max': 200000, 'currency': 'USD', 'interval': 'year'}]}}, 1),
        ('no_salary', 'Staff Engineer', now - timedelta(days=2), now - timedelta(minutes=5), {}, 1),
    ]
    with connect(tmp) as conn:
        cid = upsert_company(conn, 'EvalCorp', 'greenhouse', 'evalcorp')
        for ext_id, title, posted_at, first_seen, sig, is_us in items:
            ranges = (sig.get('salary') or {}).get('ranges') or []
            max_yr = max(
                (r['max'] for r in ranges if r.get('currency') == 'USD' and r.get('interval') == 'year'),
                default=None,
            )
            conn.execute(
                """INSERT INTO jobs (
                   company_id, ext_id, title, location, url, canonical_url, posted_at,
                   first_seen, last_seen, is_active, discovered_live, signals, is_us, states,
                   remote, max_annual_usd, has_salary
                ) VALUES (?,?,?,?,?,?,?,?,?,1,0,?,?,?,?,?,?)""",
                (
                    cid, ext_id, title, 'New York, NY' if is_us == 1 else ('London, UK' if is_us == 0 else 'Remote'),
                    f'https://example.com/{ext_id}', f'https://example.com/{ext_id}',
                    fmt(posted_at) if posted_at else None, fmt(first_seen), fmt(now),
                    json.dumps(sig), is_us, json.dumps(['NY'] if is_us == 1 else []), 0 if is_us is not None else 1,
                    max_yr, 1 if ranges else 0,
                ),
            )
    return tmp


def build_hard_cases():
    from app.sqlite_store import list_jobs_with_total
    from app.sqlite_store import stats as sqlite_stats

    fresh_db = _build_freshness_fixture_db()

    def _fresh_ids(hours=720, date_field='posted', sort='newest_posted', us=True, min_comp=None):
        rows, total = list_jobs_with_total(
            hours=hours, date_field=date_field, sort=sort, us=us, min_comp=min_comp,
            limit=50, db_path=fresh_db,
        )
        return [r['url'].rsplit('/', 1)[-1] for r in rows], total

    return [
        # ---- HARD AI/ML: Title + Department Guardrails (14 cases) ----
        {
            'id': 'hard_ai_01', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'Dept guard: Software Engineer in Growth Marketing',
            'run': lambda: 'ai_ml' in classify_category('Software Engineer, AI', 'Growth Marketing'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_02', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'Dept guard: AI Engineer in Customer Success',
            'run': lambda: 'ai_ml' in classify_category('AI Engineer', 'Customer Success'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_03', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'Dept guard: ML Systems Engineer in Go-To-Market',
            'run': lambda: 'ai_ml' in classify_category('ML Systems Engineer', 'Go-To-Market'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_04', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'Dept guard: Data & AI Engineer in Revenue Operations',
            'run': lambda: 'ai_ml' in classify_category('Data and AI Engineer', 'Revenue Operations'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_05', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'Marketing AI: Demand Gen Manager, Generative AI',
            'run': lambda: 'ai_ml' in classify_category('Demand Gen Manager, Generative AI'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_06', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'Marketing AI: Growth Marketing Lead - AI',
            'run': lambda: 'ai_ml' in classify_category('Growth Marketing Lead - AI'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_07', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'Sales AI: GTM Strategist, AI Products',
            'run': lambda: 'ai_ml' in classify_category('GTM Strategist, AI Products'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_08', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'Frontend AI: Staff Frontend Developer (AI Studio)',
            'run': lambda: 'ai_ml' in classify_category('Staff Frontend Developer (AI Studio)'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_09', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'TPM AI: Senior TPM, LLM Infrastructure',
            'run': lambda: 'ai_ml' in classify_category('Senior TPM, LLM Infrastructure'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_10', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': False,
            'label': 'Sales AI: AI Solutions Architect',
            'run': lambda: 'ai_ml' in classify_category('AI Solutions Architect'),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_ai_11', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': True,
            'label': 'TP w/ dept: Software Engineer, AI in Machine Learning',
            'run': lambda: 'ai_ml' in classify_category('Software Engineer, AI', 'Machine Learning'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_ai_12', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': True,
            'label': 'TP w/ dept: Applied Scientist in Core AI',
            'run': lambda: 'ai_ml' in classify_category('Applied Scientist', 'Core AI'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_ai_13', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': True,
            'label': 'TP w/ dept: Research Engineer in Foundation Models',
            'run': lambda: 'ai_ml' in classify_category('Research Engineer', 'Foundation Models'),
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_ai_14', 'category': 'AI/ML Precision', 'tier': 'hard', 'expected_positive': True,
            'label': 'TP: LLM Post-Training Engineer',
            'run': lambda: 'ai_ml' in classify_category('LLM Post-Training Engineer', 'Training Systems'),
            'expect': lambda r: r is True,
        },

        # ---- HARD LOCATION: Lookalike Cities & Foreign Traps (12 cases) ----
        {
            'id': 'hard_loc_01', 'category': 'Location', 'tier': 'hard', 'expected_positive': True,
            'label': 'Wilmington, MA is MA (not Wilmington, DE)',
            'run': lambda: parse_location('Wilmington, MA'),
            'expect': lambda r: r['is_us'] is True and r['states'] == ['MA'],
        },
        {
            'id': 'hard_loc_02', 'category': 'Location', 'tier': 'hard', 'expected_positive': True,
            'label': 'Newark, NJ is NJ (not Newark, DE)',
            'run': lambda: parse_location('Newark, NJ'),
            'expect': lambda r: r['is_us'] is True and r['states'] == ['NJ'],
        },
        {
            'id': 'hard_loc_03', 'category': 'Location', 'tier': 'hard', 'expected_positive': True,
            'label': 'Newark, DE is DE (not NJ)',
            'run': lambda: parse_location('Newark, DE'),
            'expect': lambda r: r['is_us'] is True and r['states'] == ['DE'],
        },
        {
            'id': 'hard_loc_04', 'category': 'Location', 'tier': 'hard', 'expected_positive': False,
            'label': 'Cambridge, UK is foreign (not MA)',
            'run': lambda: parse_location('Cambridge, UK'),
            'expect': lambda r: r['is_us'] is False and r['states'] == [],
        },
        {
            'id': 'hard_loc_05', 'category': 'Location', 'tier': 'hard', 'expected_positive': True,
            'label': 'Paris, TX is US TX (not France)',
            'run': lambda: parse_location('Paris, TX'),
            'expect': lambda r: r['is_us'] is True and r['states'] == ['TX'],
        },
        {
            'id': 'hard_loc_06', 'category': 'Location', 'tier': 'hard', 'expected_positive': True,
            'label': 'Vancouver, WA is US WA (not Canada)',
            'run': lambda: parse_location('Vancouver, WA'),
            'expect': lambda r: r['is_us'] is True and r['states'] == ['WA'],
        },
        {
            'id': 'hard_loc_07', 'category': 'Location', 'tier': 'hard', 'expected_positive': False,
            'label': 'London, ON, Canada is foreign',
            'run': lambda: parse_location('London, ON, Canada'),
            'expect': lambda r: r['is_us'] is False and r['states'] == [],
        },
        {
            'id': 'hard_loc_08', 'category': 'Location', 'tier': 'hard', 'expected_positive': True,
            'label': 'Dublin, OH is US OH (not Ireland)',
            'run': lambda: parse_location('Dublin, OH'),
            'expect': lambda r: r['is_us'] is True and r['states'] == ['OH'],
        },
        {
            'id': 'hard_loc_09', 'category': 'Location', 'tier': 'hard', 'expected_positive': False,
            'label': 'Remote - Canada is foreign',
            'run': lambda: parse_location('Remote - Canada'),
            'expect': lambda r: r['is_us'] is False and r['remote'] is True,
        },
        {
            'id': 'hard_loc_10', 'category': 'Location', 'tier': 'hard', 'expected_positive': False,
            'label': 'Remote - EMEA is foreign',
            'run': lambda: parse_location('Remote - EMEA'),
            'expect': lambda r: r['is_us'] is False and r['remote'] is True,
        },
        {
            'id': 'hard_loc_11', 'category': 'Location', 'tier': 'hard', 'expected_positive': True,
            'label': 'Multi-city Miami, FL; Toronto, ON flags US FL',
            'run': lambda: parse_location('Miami, FL; Toronto, ON'),
            'expect': lambda r: r['is_us'] is True and 'FL' in r['states'],
        },
        {
            'id': 'hard_loc_12', 'category': 'Location', 'tier': 'hard', 'expected_positive': True,
            'label': 'Hybrid - Philadelphia, PA classified PA',
            'run': lambda: parse_location('Hybrid - Philadelphia, PA'),
            'expect': lambda r: r['is_us'] is True and r['states'] == ['PA'],
        },

        # ---- HARD FRESHNESS & COUNTS (10 cases) ----
        {
            'id': 'hard_fr_01', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': True,
            'label': '2h-old posting included in Fresh (<=30d posted)',
            'run': lambda: 'fresh_2h' in _fresh_ids()[0],
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_fr_02', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': True,
            'label': '29d-old posting included in Fresh (<=30d posted)',
            'run': lambda: 'fresh_29d' in _fresh_ids()[0],
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_fr_03', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': False,
            'label': '31d-old posting excluded from Fresh (<=30d posted)',
            'run': lambda: 'stale_31d' in _fresh_ids()[0],
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_fr_04', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': False,
            'label': '679d-old job discovered today excluded from Fresh',
            'run': lambda: 'stale_679d' in _fresh_ids()[0],
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_fr_05', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': False,
            'label': 'Null posted_at discovered today excluded from Fresh',
            'run': lambda: 'null_posted' in _fresh_ids()[0],
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_fr_06', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': True,
            'label': 'Sort newest_posted puts 2h job before 29d job',
            'run': lambda: (lambda ids: ids.index('fresh_2h') < ids.index('fresh_29d'))(_fresh_ids()[0]),
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_fr_07', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': True,
            'label': 'Sort newest_posted puts NULL posted_at LAST',
            'run': lambda: _fresh_ids(
                hours=24 * 1000, date_field='discovered', sort='newest_posted'
            )[0][-1] == 'null_posted',
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_fr_08', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': True,
            'label': 'Stats exact sum: US + Intl + Unlocated == Total',
            'run': lambda: (
                lambda s: s['active_us_jobs'] + s['active_intl_jobs'] + s['active_unknown_location_jobs']
                == s['active_jobs']
            )(sqlite_stats(fresh_db)),
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_fr_09', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': True,
            'label': 'Fresh US count matches stats posted_last_30d_us',
            'run': lambda: _fresh_ids()[1] == sqlite_stats(fresh_db)['posted_last_30d_us'],
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_fr_10', 'category': 'Freshness & Counts', 'tier': 'hard', 'expected_positive': False,
            'label': 'US filter excludes international fresh job',
            'run': lambda: 'intl_fresh' in _fresh_ids(us=True)[0],
            'expect': lambda r: r is False,
        },

        # ---- HARD PAY FLOOR: $600K & Currency/Period Edge Cases (8 cases) ----
        {
            'id': 'hard_pay_01', 'category': 'Pay Floor', 'tier': 'hard', 'expected_positive': False,
            'label': '$600K SQLite query removes no_salary and low_200k',
            'run': lambda: _fresh_ids(min_comp=600000)[0],
            'expect': lambda r: r == ['high_650k'],
        },
        {
            'id': 'hard_pay_02', 'category': 'Pay Floor', 'tier': 'hard', 'expected_positive': False,
            'label': '$600K excludes $599,999 USD/year',
            'run': lambda: _pay_case([{'min': 300000, 'max': 599999, 'currency': 'USD', 'interval': 'year'}], 600000),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_pay_03', 'category': 'Pay Floor', 'tier': 'hard', 'expected_positive': True,
            'label': '$600K accepts exact $600,000 USD/year',
            'run': lambda: _pay_case([{'min': 400000, 'max': 600000, 'currency': 'USD', 'interval': 'year'}], 600000),
            'expect': lambda r: r is True,
        },
        {
            'id': 'hard_pay_04', 'category': 'Pay Floor', 'tier': 'hard', 'expected_positive': False,
            'label': '$600K USD excludes $750K CAD/year',
            'run': lambda: _pay_case([{'min': 500000, 'max': 750000, 'currency': 'CAD', 'interval': 'year'}], 600000),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_pay_05', 'category': 'Pay Floor', 'tier': 'hard', 'expected_positive': False,
            'label': '$600K USD excludes $750K EUR/year',
            'run': lambda: _pay_case([{'min': 500000, 'max': 750000, 'currency': 'EUR', 'interval': 'year'}], 600000),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_pay_06', 'category': 'Pay Floor', 'tier': 'hard', 'expected_positive': False,
            'label': '$600K USD excludes $750K with null currency',
            'run': lambda: _pay_case([{'min': 500000, 'max': 750000, 'currency': None, 'interval': 'year'}], 600000),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_pay_07', 'category': 'Pay Floor', 'tier': 'hard', 'expected_positive': False,
            'label': '$600K/year excludes $750K/month',
            'run': lambda: _pay_case([{'min': 500000, 'max': 750000, 'currency': 'USD', 'interval': 'month'}], 600000),
            'expect': lambda r: r is False,
        },
        {
            'id': 'hard_pay_08', 'category': 'Pay Floor', 'tier': 'hard', 'expected_positive': False,
            'label': '$600K excludes null-salary posting',
            'run': lambda: _pay_case([], 600000, keep_unknown=False),
            'expect': lambda r: r is False,
        },

        # ---- HARD SALARY PARSING: Typos, Duplicates, Equity, Structured (12 cases) ----
        {
            'id': 'hard_sal_01', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': True,
            'label': 'Affirm typo: $20,400 - $264,000 normalized to $204,000',
            'run': lambda: _first_salary({'content': 'Base pay range: $20,400 - $264,000 per year USD.'}),
            'expect': lambda r: (
                r.get('min') == 204000.0 and r.get('max') == 264000.0 and r.get('note') == 'employer_typo_normalized'
            ),
        },
        {
            'id': 'hard_sal_02', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': True,
            'label': 'Oscar Health typo: $240,00 - $250,000 normalized to $240,000',
            'run': lambda: _first_salary({'content': 'Base salary: $240,00 - $250,000 per year USD.'}),
            'expect': lambda r: (
                r.get('min') == 240000.0 and r.get('max') == 250000.0 and r.get('note') == 'employer_typo_normalized'
            ),
        },
        {
            'id': 'hard_sal_03', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': False,
            'label': 'Non-typo $20,000 - $200,000 NOT collapsed to $200,000',
            'run': lambda: _first_salary({'content': 'Base pay range: $20,000 - $200,000 per year USD.'}),
            'expect': lambda r: r.get('min') == 20000.0 and r.get('max') == 200000.0,
        },
        {
            'id': 'hard_sal_04', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': False,
            'label': 'Affirm equity range excluded: New hire equity $24,000 - $36,000',
            'run': lambda: enrich({'content': 'New hire equity: $24,000 - $36,000 USD per year.'}, 'https://x')['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'hard_sal_05', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': False,
            'label': 'RSU annual refresh range excluded',
            'run': lambda: enrich({'content': 'Annual refresh RSU grant: $40,000 - $60,000 USD.'}, 'https://x')['salary']['ranges'],
            'expect': lambda r: r == [],
        },
        {
            'id': 'hard_sal_06', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': True,
            'label': 'Bonus mentioned before explicit base salary range preserved',
            'run': lambda: _first_salary(
                {'content': 'Eligible for annual bonus, base salary range: $150,000 - $180,000 USD per year.'}
            ),
            'expect': lambda r: _sal_key(r) == (150000.0, 180000.0, 'USD', 'year'),
        },
        {
            'id': 'hard_sal_07', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': True,
            'label': 'Dedupes structured + posting_text identical range (Polymarket)',
            'run': lambda: enrich({
                'compensation': {'summaryComponents': [
                    {'compensationType': 'Salary', 'minValue': 400000, 'maxValue': 500000,
                     'currencyCode': 'USD', 'interval': '1 YEAR'}]},
                'content': 'Base salary range: $400,000 - $500,000 per year.',
            }, 'https://x')['salary']['ranges'],
            'expect': lambda r: len(r) == 1 and r[0].get('source') == 'structured' and r[0].get('currency') == 'USD',
        },
        {
            'id': 'hard_sal_08', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': True,
            'label': 'Dedupes USD vs None duplicate range (Flexport)',
            'run': lambda: enrich({
                'content': 'Pay $76,000 - $95,000. Base pay $76,000 - $95,000 USD.',
            }, 'https://x')['salary']['ranges'],
            'expect': lambda r: len(r) == 1 and r[0].get('currency') == 'USD',
        },
        {
            'id': 'hard_sal_09', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': True,
            'label': 'Drops interval=None duplicate when exact pair has interval',
            'run': lambda: enrich({
                'content': 'Hourly pay $28 - $28. Hourly rate $28/hr USD.',
            }, 'https://x')['salary']['ranges'],
            'expect': lambda r: len(r) == 1 and r[0].get('interval') == 'hour',
        },
        {
            'id': 'hard_sal_10', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': True,
            'label': 'Jerry.ai structured $19-$21/yr with hourly text -> hour',
            'run': lambda: _first_salary({
                'compensation': {'summaryComponents': [
                    {'compensationType': 'Salary', 'minValue': 19, 'maxValue': 21,
                     'currencyCode': 'USD', 'interval': '1 YEAR'}]},
                'content': 'Hourly wage of $19.00 - $21.00 per hour.',
            }),
            'expect': lambda r: r.get('interval') == 'hour' and r.get('max') == 21,
        },
        {
            'id': 'hard_sal_11', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': True,
            'label': 'Replit structured $230-$350/yr scaled to $230K-$350K',
            'run': lambda: _first_salary({
                'compensation': {'summaryComponents': [
                    {'compensationType': 'Salary', 'minValue': 230, 'maxValue': 350,
                     'currencyCode': 'USD', 'interval': '1 YEAR'}]},
                'content': 'Competitive security architect compensation.',
            }),
            'expect': lambda r: (
                r.get('min') == 230000 and r.get('max') == 350000 and r.get('note') == 'scaled_thousands'
            ),
        },
        {
            'id': 'hard_sal_12', 'category': 'Salary Parsing', 'tier': 'hard', 'expected_positive': False,
            'label': 'No-salary Amazon job stays empty (never fabricated)',
            'run': lambda: enrich(
                {'description': 'Certified Pharmacy Technician. Full-time shift.', 'country_code': 'USA'},
                url='https://www.amazon.jobs/en/jobs/10638982/pharm-tech',
            )['salary']['ranges'],
            'expect': lambda r: r == [],
        },
    ]


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def _infer_expected_positive(case: dict) -> bool:
    if 'expected_positive' in case:
        return bool(case['expected_positive'])
    label = case['label'].lower()
    if any(tok in label for tok in ('fp rejected', 'reject ', 'excluded', 'does not', 'foreign', 'not ', 'stays ')):
        return False
    return True


def _prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return round(precision, 4), round(recall, 4), round(f1, 4)


def run_benchmark(output_path: Path | None = None) -> dict:
    cases = build_cases() + build_hard_cases()
    results = []
    latencies = []
    by_cat: dict[str, dict] = {}

    for case in cases:
        t0 = time.perf_counter()
        actual = case['run']()
        passed = bool(case['expect'](actual))
        ms = round((time.perf_counter() - t0) * 1000, 3)
        latencies.append(ms)
        exp_pos = _infer_expected_positive(case)
        tier = case.get('tier', 'core')
        if exp_pos:
            outcome = 'tp' if passed else 'fn'
        else:
            outcome = 'tn' if passed else 'fp'
        results.append({
            'id': case['id'],
            'category': case['category'],
            'tier': tier,
            'label': case['label'],
            'expected_positive': exp_pos,
            'outcome': outcome,
            'passed': passed,
            'latency_ms': ms,
        })
        cat = by_cat.setdefault(
            case['category'],
            {
                'category': case['category'], 'cases': 0, 'passed': 0,
                'tp': 0, 'fp': 0, 'tn': 0, 'fn': 0, 'latencies': [],
            },
        )
        cat['cases'] += 1
        cat['passed'] += 1 if passed else 0
        cat[outcome] += 1
        cat['latencies'].append(ms)

    passed_total = sum(1 for r in results if r['passed'])
    hard_total = sum(1 for r in results if r['tier'] == 'hard')
    hard_passed = sum(1 for r in results if r['tier'] == 'hard' and r['passed'])
    total = len(results)
    accuracy = round(passed_total / total, 4) if total else 0.0

    cat_summary = []
    for c in by_cat.values():
        prec, rec, f1 = _prf(c['tp'], c['fp'], c['fn'])
        cat_summary.append({
            'category': c['category'],
            'total': c['cases'],
            'cases': c['cases'],
            'passed': c['passed'],
            'tp': c['tp'],
            'fp': c['fp'],
            'tn': c['tn'],
            'fn': c['fn'],
            'precision': prec,
            'recall': rec,
            'f1': f1,
            'accuracy': round(c['passed'] / c['cases'], 4),
            'avg_latency_ms': round(sum(c['latencies']) / c['cases'], 3),
        })

    macro_p = round(sum(c['precision'] for c in cat_summary) / len(cat_summary), 4) if cat_summary else 0.0
    macro_r = round(sum(c['recall'] for c in cat_summary) / len(cat_summary), 4) if cat_summary else 0.0
    macro_f1 = round(sum(c['f1'] for c in cat_summary) / len(cat_summary), 4) if cat_summary else 0.0

    tp_all = sum(c['tp'] for c in cat_summary)
    fp_all = sum(c['fp'] for c in cat_summary)
    tn_all = sum(c['tn'] for c in cat_summary)
    fn_all = sum(c['fn'] for c in cat_summary)
    micro_p, micro_r, micro_f1 = _prf(tp_all, fp_all, fn_all)

    report = {
        'run_at': datetime.now(UTC).isoformat(),
        'total_cases': total,
        'engine': 'Rule-based Evidence Extraction + Title/Dept Guardrails + Strict Pay Floor + Posted Freshness',
        'metrics': {
            'macro_precision': macro_p,
            'macro_recall': macro_r,
            'macro_f1': macro_f1,
            'micro_precision': micro_p,
            'micro_recall': micro_r,
            'micro_f1': micro_f1,
            'tp': tp_all,
            'fp': fp_all,
            'tn': tn_all,
            'fn': fn_all,
            'hard_cases': hard_total,
            'hard_passed': hard_passed,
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
    print(
        f"JobRadar Eval ({report['total_cases']} cases, {m['hard_cases']} hard): "
        f"Macro P={m['macro_precision']:.3f} R={m['macro_recall']:.3f} F1={m['macro_f1']:.3f} | "
        f"TP={m['tp']} FP={m['fp']} TN={m['tn']} FN={m['fn']} | "
        f"p50={m['latency_p50_ms']}ms p95={m['latency_p95_ms']}ms"
    )
    for c in report['by_category']:
        print(
            f"  - {c['category']:<22} {c['passed']:>2}/{c['total']:<2} "
            f"TP={c['tp']:<2} FP={c['fp']:<2} TN={c['tn']:<2} FN={c['fn']:<2} "
            f"P={c['precision']:.3f} R={c['recall']:.3f} F1={c['f1']:.3f}"
        )
    if m['failed']:
        for r in report['cases']:
            if not r['passed']:
                print(f"  FAIL {r['id']} ({r['tier']}, {r['outcome']}): {r['label']}")
        sys.exit(1)


if __name__ == '__main__':
    main()
