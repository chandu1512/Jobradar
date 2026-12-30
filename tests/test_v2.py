"""Comprehensive regression tests for JobRadar v2 fixes, Workday, SQLite backend, and new API endpoints."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from app import sqlite_store
from app.api import app
from app.career_fetchers import parse_workday_slug, workday
from app.discovery.sources import slug_from_url
from app.entry_level import classify as classify_entry
from app.location import from_raw
from app.ratelimit import HostRateLimiter
from app.signals import enrich
from app.worker import recover_abandoned


class ParserRegressionTests(unittest.TestCase):
    def test_opt_case_sensitive_avoids_false_positives(self):
        self.assertFalse(enrich({'content': 'Users can opt-in or opt out anytime.'}, 'https://x')['opt']['mentioned'])
        self.assertTrue(enrich({'content': 'OPT candidates welcome.'}, 'https://x')['opt']['mentioned'])
        self.assertTrue(enrich({'content': 'CPT eligible internship.'}, 'https://x')['opt']['mentioned'])
        self.assertTrue(enrich({'content': 'Optional practical training accepted.'}, 'https://x')['opt']['mentioned'])

    def test_salary_k_multiplier_and_interval_normalization(self):
        r = enrich({'content': 'Base salary range: $80 - $120k/yr USD.'}, 'https://x')['salary']['ranges'][0]
        self.assertEqual((r['min'], r['max'], r['currency'], r['interval']), (80000.0, 120000.0, 'USD', 'year'))

        h = enrich({'content': 'Hourly pay: $25 - $35/hr USD.'}, 'https://x')['salary']['ranges'][0]
        self.assertEqual((h['min'], h['max'], h['interval']), (25.0, 35.0, 'hour'))

    def test_prior_sentence_bonus_does_not_mask_base_salary(self):
        r = enrich({'content': 'We have an annual bonus. Base salary: $115,000 per year.'}, 'https://x')['salary']['ranges']
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]['min'], r[0]['kind'], r[0]['interval']), (115000.0, 'fixed', 'year'))

    def test_html_blocks_split_sentences(self):
        html_text = '<p>We offer visa sponsorship for full-time roles.</p><li>We do not sponsor internships.</li>'
        self.assertEqual(enrich({'content': html_text}, 'https://x')['sponsorship']['status'], 'conflicting')

    def test_no_sponsorship_required_is_not_denial(self):
        res = enrich({'content': 'No visa sponsorship is required for this event.'}, 'https://x')
        self.assertEqual(res['sponsorship']['status'], 'unknown')

    def test_contraction_denial_and_direct_offer(self):
        denied = enrich({'content': "We don't sponsor visas."}, 'https://x')['sponsorship']['status']
        offered = enrich({'content': 'Yes, we sponsor H-1B visas.'}, 'https://x')['sponsorship']['status']
        self.assertEqual(denied, 'not_offered')
        self.assertEqual(offered, 'offered')

    def test_entry_level_domain_modifiers(self):
        self.assertEqual(classify_entry('1+ years of software engineering experience.')[0]['status'], 'entry_evidence')
        self.assertEqual(classify_entry('Up to 2 years of data analytics experience.')[0]['status'], 'entry_evidence')


class WorkdayTests(unittest.TestCase):
    def test_workday_slug_parsing_and_validation(self):
        self.assertEqual(
            slug_from_url('https://salesforce.wd12.myworkdayjobs.com/en-US/External_Career_Site/job/123'),
            ('workday', 'salesforce|External_Career_Site|salesforce.wd12.myworkdayjobs.com'),
        )
        with self.assertRaises(ValueError):
            parse_workday_slug('evil|site|evil.example.com')

    def test_workday_fetcher_normalizes_and_paginates(self):
        def respond(request):
            payload = {
                'total': 1,
                'jobPostings': [{
                    'title': 'Software Engineer',
                    'externalPath': '/job/San-Francisco/Software-Engineer_R123',
                    'locationsText': 'San Francisco, CA',
                }],
            }
            return httpx.Response(200, json=payload)

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            jobs = workday(client, 'acme|Careers|acme.wd5.myworkdayjobs.com')
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['ext_id'], 'Software-Engineer_R123')
        self.assertIn('/en-US/Careers/job/', jobs[0]['url'])


class RateLimitAndRecoveryTests(unittest.TestCase):
    def test_rate_limiter_accepts_url(self):
        limiter = HostRateLimiter(0.0)
        limiter.wait('https://boards-api.greenhouse.io/v1/boards/stripe/jobs')

    def test_worker_recover_abandoned_claims_and_acks(self):
        r = MagicMock()
        r.xautoclaim.return_value = ('0-0', [('1-0', {'company_id': '1', 'ats': 'greenhouse', 'slug': 'stripe'})], [])
        with patch('app.worker.process') as proc:
            count = recover_abandoned(r, MagicMock(), min_idle_ms=1000)
        self.assertEqual(count, 1)
        proc.assert_called_once()
        r.xack.assert_called_once()


class SqliteApiIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'test.db'
        sqlite_store.init_db(self.db_path)
        with sqlite_store.connect(self.db_path) as conn:
            cid = sqlite_store.upsert_company(conn, 'Acme Corp', 'greenhouse', 'acme')
            jobs = [
                {
                    'ext_id': '1', 'title': 'New Grad Software Engineer', 'location': 'San Francisco, CA',
                    'url': 'https://boards.greenhouse.io/acme/jobs/1', 'posted_at': '2026-12-29T10:00:00Z',
                    'raw': {
                        'content': (
                            'Base salary range $120,000 - $150,000 per year USD. '
                            'We offer visa sponsorship. 0-2 years of experience.'
                        ),
                    },
                },
                {
                    'ext_id': '2', 'title': '=FORMULA(Title)', 'location': 'London, UK',
                    'url': 'https://boards.greenhouse.io/acme/jobs/2', 'posted_at': '2026-12-28T10:00:00Z',
                    'raw': {'content': 'We cannot sponsor visas.'},
                },
                {
                    'ext_id': '3', 'title': 'Data Analyst', 'location': 'New York, NY',
                    'url': 'https://boards.greenhouse.io/acme/jobs/3', 'posted_at': '2026-12-29T12:00:00Z',
                    'raw': {'content': 'Hourly pay $30 - $40/hr USD. Great team.'},
                },
            ]
            sqlite_store.upsert_company_jobs(
                conn, cid, jobs, complete=True, loc_fn=from_raw, enrich_fn=enrich, ats='greenhouse'
            )
            sqlite_store.rebuild_fts(conn)
        self.env = patch.dict(os.environ, {'JOBRADAR_MODE': 'sqlite', 'SQLITE_PATH': str(self.db_path)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    async def test_full_sqlite_api_flow(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            # Health & stats
            h = await client.get('/health')
            self.assertEqual(h.status_code, 200)
            self.assertEqual(h.json()['mode'], 'sqlite')

            st = (await client.get('/stats')).json()
            self.assertEqual(st['active_us_jobs'], 2)
            self.assertEqual(st['salary_disclosed_count'], 2)
            self.assertEqual(st['sponsorship_offered_count'], 1)

            # Filter US + sponsorship offered + sort
            jobs = (await client.get('/jobs?sponsorship=offered&hours=24')).json()
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]['title'], 'New Grad Software Engineer')

            # Job detail endpoint
            detail = await client.get(f"/jobs/{jobs[0]['id']}")
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.json()['company'], 'Acme Corp')

            # Private workspace & application sync + export
            ws = (await client.post('/workspaces')).json()
            headers = {'Authorization': f"Bearer {ws['token']}"}
            sync = await client.post('/applications', headers=headers, json=[{
                'company': 'Acme Corp', 'title': 'New Grad Software Engineer',
                'url': 'https://boards.greenhouse.io/acme/jobs/1?utm_source=email',
            }])
            self.assertEqual(sync.status_code, 200)

            remaining = (await client.get('/jobs?applied=exclude&hours=24', headers=headers)).json()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]['title'], 'Data Analyst')

            apps_csv = await client.get('/applications/export', headers=headers)
            self.assertEqual(apps_csv.status_code, 200)
            self.assertIn('New Grad Software Engineer', apps_csv.text)

            # Jobs CSV formula neutralization
            jobs_csv = await client.get('/jobs/export?us=false&hours=24')
            self.assertEqual(jobs_csv.status_code, 200)
            self.assertIn("'=FORMULA(Title)", jobs_csv.text)

            # States filters US only
            states = (await client.get('/states?hours=168&us=true')).json()
            self.assertEqual({s['state'] for s in states}, {'CA', 'NY'})

            # Sort validation
            self.assertEqual((await client.get('/jobs?sort=bogus')).status_code, 422)

            # Evals endpoint exposes Precision/Recall/F1 and >=50 hard cases
            ev = await client.get('/evals')
            self.assertEqual(ev.status_code, 200)
            ev_json = ev.json()
            self.assertGreaterEqual(ev_json['metrics']['hard_cases'], 50)
            self.assertIn('macro_precision', ev_json['metrics'])
            self.assertIn('macro_recall', ev_json['metrics'])
            self.assertIn('macro_f1', ev_json['metrics'])

            # Single-source-of-truth counts & X-Total-Count
            self.assertEqual(
                st['active_us_jobs'] + st['active_intl_jobs'] + st['active_unknown_location_jobs'],
                st['active_jobs'],
            )
            resp_paged = await client.get('/jobs?hours=24&limit=1')
            self.assertEqual(resp_paged.status_code, 200)
            self.assertEqual(len(resp_paged.json()), 1)
            self.assertEqual(resp_paged.headers['X-Total-Count'], '2')

            # Pay floor removes lower and unstated-pay jobs by default
            resp_floor = await client.get('/jobs?hours=24&min_comp=600000')
            self.assertEqual(resp_floor.status_code, 200)
            self.assertEqual(resp_floor.json(), [])
            self.assertEqual(resp_floor.headers['X-Total-Count'], '0')


class TrustworthinessRegressionTests(unittest.TestCase):
    def test_department_ai_ml_guardrails(self):
        from app.categories import annotate, classify
        self.assertNotIn('ai_ml', classify('Software Engineer, AI', 'Growth Marketing'))
        self.assertNotIn('ai_ml', classify('AI Engineer', 'Customer Success'))
        self.assertNotIn('ai_ml', classify('ML Systems Engineer', 'Go-To-Market'))
        self.assertIn('ai_ml', classify('LLM Post-Training Engineer', 'Training Systems'))
        row = annotate([{'title': 'AI Engineer', 'signals': {'department': 'Revenue Operations'}}])[0]
        self.assertNotIn('ai_ml', row['categories'])

    def test_salary_dedupe_typo_equity_and_structured_fixes(self):
        # Missing-zero typo
        res = enrich({'content': 'Base pay range: $20,400 - $264,000 per year USD.'}, 'https://x')
        self.assertEqual(res['salary']['ranges'][0]['min'], 204000.0)
        self.assertEqual(res['salary']['ranges'][0].get('note'), 'employer_typo_normalized')

        # Equity excluded, base salary after bonus preserved
        eq = enrich({'content': 'New hire equity: $24,000 - $36,000 USD per year.'}, 'https://x')
        self.assertEqual(eq['salary']['ranges'], [])
        base = enrich(
            {'content': 'Eligible for annual bonus, base salary range: $150,000 - $180,000 USD per year.'},
            'https://x',
        )
        self.assertEqual(base['salary']['ranges'][0]['interval'], 'year')

        # Dedupe structured vs posting_text
        dup = enrich({
            'compensation': {'summaryComponents': [
                {'compensationType': 'Salary', 'minValue': 400000, 'maxValue': 500000,
                 'currencyCode': 'USD', 'interval': '1 YEAR'}]},
            'content': 'Base salary range: $400,000 - $500,000 per year.',
        }, 'https://x')
        self.assertEqual(len(dup['salary']['ranges']), 1)

        # Structured anomalies: hourly & $K
        hr = enrich({
            'compensation': {'summaryComponents': [
                {'compensationType': 'Salary', 'minValue': 19, 'maxValue': 21,
                 'currencyCode': 'USD', 'interval': '1 YEAR'}]},
            'content': 'Hourly wage of $19.00 - $21.00 per hour.',
        }, 'https://x')
        self.assertEqual(hr['salary']['ranges'][0]['interval'], 'hour')
        ks = enrich({
            'compensation': {'summaryComponents': [
                {'compensationType': 'Salary', 'minValue': 230, 'maxValue': 350,
                 'currencyCode': 'USD', 'interval': '1 YEAR'}]},
            'content': 'Security architect compensation.',
        }, 'https://x')
        self.assertEqual((ks['salary']['ranges'][0]['min'], ks['salary']['ranges'][0]['max']), (230000, 350000))

    def test_us_lookalike_city_disambiguation(self):
        from app.location import parse
        self.assertEqual(parse('Paris, TX'), {'is_us': True, 'states': ['TX'], 'remote': False})
        self.assertEqual(parse('Vancouver, WA'), {'is_us': True, 'states': ['WA'], 'remote': False})
        self.assertEqual(parse('Dublin, OH'), {'is_us': True, 'states': ['OH'], 'remote': False})
        self.assertEqual(parse('Cambridge, UK')['is_us'], False)
        self.assertEqual(parse('Toronto, ON, CA')['is_us'], False)
