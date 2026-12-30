"""Automated parser & filter quality evaluation benchmark for JobRadar (100 cases).

Measures exact-match accuracy and latency across:
  - Salary Parsing (Amazon /year-to-/year, ranges, fixed, k-multiplier, ARR/funding rejection)
  - Visa & OPT (offers, denials, contractions, conflicts, opt-in false positives)
  - Entry-Level & Start Dates (0-2y, 1+y, conflicts, preferred, date validation)
  - Requirements (experience, PhD alternatives/preferences, ITAR, enrollment, grad windows)
  - Location (US states, DC vs WA, remote, foreign hubs, Toronto ON/CA)
  - AI/ML & Role Categories (adversarial non-ML false-positive rejection + true positives)
  - Pay Floor Strictness ($600K excludes $200K, unknown currency, and unstated salaries)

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
        'engine': 'Rule-based Evidence Extraction + Negative-Guarded Classifiers + Strict Pay Floor',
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
                print(f"  FAIL {r['id']}: {r['label']}")
        sys.exit(1)


if __name__ == '__main__':
    main()
