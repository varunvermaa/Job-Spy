"""Unit tests for job normalization, filters, deduplication, and collectors."""

from datetime import datetime, timezone
import tempfile
import unittest
from unittest.mock import Mock, patch

from collectors.base import DateNormalizer, Job, LocationNormalizer
from collectors.smartrecruiters import SmartRecruitersCollector
from collectors.workday import WorkdayCollector
from core.database import Database
from core.filter_ranker import (
    classify_job,
    exceeds_max_experience,
    extract_experience_range,
    filter_and_rank,
    is_location_eligible,
    load_preferences,
)


class FilterRankerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prefs = load_preferences("config/preferences.yaml")

    def test_posted_date_formats(self) -> None:
        """Check absolute and relative source dates against a fixed collection date."""
        epoch = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
        for raw, expected in [
            ("2026-12-01", "2026-12-01"), ("2026-12-02T00:30:00+05:30", "2026-12-01"),
            ("2026-12-01T10:30:00Z", "2026-12-01"), (epoch, "2026-12-01"), (epoch * 1000, "2026-12-01"),
            ("Posted Today", "2026-12-14"), ("Posted Yesterday", "2026-12-13"),
            ("Posted 2 Days Ago", "2026-12-12"), ("Posted 30+ Days Ago", "2026-11-14"),
            (None, ""), ("unknown", ""),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(DateNormalizer.to_iso_date(raw, as_of="2026-12-14"), expected)

    def test_city_aliases(self) -> None:
        """Check hub names, state codes, remote work, and fallbacks."""
        for raw, city in [
            ("Bengalūru", "Bengaluru"), ("KA, India", "Bengaluru"), ("Telangana", "Hyderabad"),
            ("Pune, MH, India", "Pune"), ("Navi Mumbai", "Mumbai"), ("Gurugram", "Delhi NCR"),
            ("DL, India", "Delhi NCR"), ("TN, India", "Chennai"), ("Work-from-home", "Remote (India)"),
            ("Surat, India", "Other India"), ("", "Other"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(LocationNormalizer.extract_city(raw), city)

    def test_experience_and_location_sql_filters(self) -> None:
        """Check inclusive experience buckets and exact location filtering together."""
        specs = [("0-2 years", "Bangalore"), ("1+ years", "Pune"), ("2–4 years", "Bengaluru"),
                 ("Fresher", "Bengaluru"), ("4-year degree required", "Bengaluru")]
        jobs = [classify_job(Job("Software Engineer", f"Co{i}", location, "lever", f"https://example.com/{i}",
                                 full_description=description), self.prefs)
                for i, (description, location) in enumerate(specs)]
        self.assertEqual([(job.min_yoe, job.max_yoe) for job in jobs], [(0, 2), (1, None), (2, 4), (0, 1), (None, None)])
        self.assertEqual(extract_experience_range("Graduate Engineer", ""), (0, 1))
        with tempfile.TemporaryDirectory() as directory:
            db = Database(f"{directory}/jobs.db")
            db.upsert_jobs(jobs)
            for bucket, expected in [("all", {"Co0", "Co2", "Co3", "Co4"}), ("0-1", {"Co0", "Co3"}),
                                     ("1-2", {"Co0", "Co2", "Co3"}), ("2-4", {"Co2"}), ("unspecified", {"Co4"})]:
                with self.subTest(bucket=bucket):
                    found = db.query_jobs(exp_bucket=bucket, location="Bengaluru")
                    self.assertEqual({job["company"] for job in found}, expected)
            self.assertEqual(db.get_available_locations(), ["Bengaluru", "Pune"])

    def test_experience_parser_rejects_over_two_years(self) -> None:
        self.assertTrue(exceeds_max_experience("Requires 4+ years of Python", max_years=2))
        self.assertTrue(exceeds_max_experience("Experience: 3-5 yrs in backend", max_years=2))
        self.assertTrue(exceeds_max_experience("Minimum 3 years of software development", max_years=2))
        self.assertTrue(exceeds_max_experience("At least 4 years building APIs", max_years=2))
        self.assertTrue(
            exceeds_max_experience(
                "Must have a proven track record of leading engineering teams",
                max_years=2,
            )
        )
        self.assertTrue(
            exceeds_max_experience(
                "We are looking for a senior-level automation engineer.",
                max_years=2,
            )
        )
        self.assertTrue(
            exceeds_max_experience(
                "4-year CS degree and 4+ years of backend experience",
                max_years=2,
            )
        )

    def test_experience_parser_allows_entry_level_and_degree_durations(self) -> None:
        self.assertFalse(exceeds_max_experience("0-2 years of experience with Python", max_years=2))
        self.assertFalse(exceeds_max_experience("1-2 yrs experience in REST APIs", max_years=2))
        self.assertFalse(exceeds_max_experience("4-year CS degree required", max_years=2))
        self.assertFalse(exceeds_max_experience("4 years bachelor's degree in CS", max_years=2))
        self.assertFalse(exceeds_max_experience("Fresher welcome! Apply now.", max_years=2))
        self.assertFalse(
            exceeds_max_experience(
                "Airbus has over 50 years of aerospace innovation across the globe.",
                max_years=2,
            )
        )

    def test_remote_and_location_filtering(self) -> None:
        locs = self.prefs["locations"]
        self.assertFalse(is_location_eligible("Remote - US", locs))
        self.assertFalse(is_location_eligible("Remote - EMEA", locs))
        self.assertFalse(is_location_eligible("Remote - Europe", locs))
        self.assertFalse(is_location_eligible("United States", locs))
        self.assertFalse(is_location_eligible("Indiana - Indianapolis", locs))
        self.assertFalse(is_location_eligible("Remote", locs))

        self.assertTrue(is_location_eligible("Remote - India", locs))
        self.assertTrue(is_location_eligible("Remote, Global", locs))
        self.assertTrue(is_location_eligible("Remote (APAC)", locs))
        self.assertTrue(is_location_eligible("Bengaluru, India", locs))
        self.assertTrue(is_location_eligible("Pune", locs))

    def test_four_tier_classification(self) -> None:
        # 1. primary: entry-level + India + roles_include + +20 boost
        primary_job = classify_job(
            Job(
                title="Associate Software Engineer (0-2 Years)",
                company="Barclays",
                location="Pune, India",
                source="workday",
                apply_url="https://example.com/p1",
                full_description="0-2 years experience. Python, Docker, Linux, SQL, Git.",
            ),
            self.prefs,
        )
        self.assertEqual(primary_job.match_tier, "primary")
        self.assertEqual(primary_job.tier_reason, "")

        # 2. primary allows Associate Consultant / Cloud Support Specialist (removed standalone blocks)
        specialist_job = classify_job(
            Job(
                title="Associate Cloud Engineer & Support Specialist",
                company="Freshworks",
                location="Bengaluru, India",
                source="smartrecruiters",
                apply_url="https://example.com/p2",
                full_description="0-1 years. AWS, Linux, Docker, Python.",
            ),
            self.prefs,
        )
        self.assertEqual(specialist_job.match_tier, "primary")

        # 3. stretch: Level II or 2-4 / 3-4 yrs experience
        stretch_level = classify_job(
            Job(
                title="Software Engineer II",
                company="Stripe",
                location="Bengaluru, India",
                source="greenhouse",
                apply_url="https://example.com/s1",
                full_description="Python, AWS, SQL.",
            ),
            self.prefs,
        )
        self.assertEqual(stretch_level.match_tier, "stretch")
        self.assertIn("Level II", stretch_level.tier_reason)

        stretch_exp = classify_job(
            Job(
                title="Backend Engineer",
                company="Razorpay",
                location="Bengaluru, India",
                source="greenhouse",
                apply_url="https://example.com/s2",
                full_description="Looking for 2-4 years of experience in Python and REST APIs.",
            ),
            self.prefs,
        )
        self.assertEqual(stretch_exp.match_tier, "stretch")
        self.assertIn("2–4 yrs", stretch_exp.tier_reason)

        # 4. near_miss: Senior tech role on direct ATS board failing on 1-2 parameters
        near_miss_job = classify_job(
            Job(
                title="Senior Software Engineer",
                company="Rubrik",
                location="Bengaluru, India",
                source="greenhouse",
                apply_url="https://example.com/nm1",
                full_description="5+ years experience with Python, Kubernetes, Linux.",
            ),
            self.prefs,
        )
        self.assertEqual(near_miss_job.match_tier, "near_miss")
        self.assertIn("senior", near_miss_job.tier_reason)

        # 5. dropped: non-tech, US Remote, or executive (Director / VP / 7+ yrs)
        for bad_job in [
            Job(
                title="Software Engineer",
                company="Stripe",
                location="Remote - US",
                source="greenhouse",
                apply_url="https://example.com/d1",
                full_description="Python",
            ),
            Job(
                title="Account Executive",
                company="Freshworks",
                location="Bengaluru, India",
                source="smartrecruiters",
                apply_url="https://example.com/d2",
                full_description="Enterprise sales",
            ),
            Job(
                title="Director of Engineering",
                company="Swiggy",
                location="Bengaluru, India",
                source="smartrecruiters",
                apply_url="https://example.com/d3",
                full_description="10+ years leadership",
            ),
        ]:
            res = classify_job(bad_job, self.prefs)
            self.assertEqual(res.match_tier, "dropped", f"Expected dropped for {bad_job.title}")

        # filter_and_rank excludes dropped jobs
        kept = filter_and_rank([primary_job, stretch_level, near_miss_job], self.prefs)
        self.assertEqual(len(kept), 3)

    def test_cross_source_deduplication_prefers_direct_ats(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(f"{tmpdir}/test.db")
            indeed_job = Job(
                title="Software Engineer - AI",
                company="Barclays",
                location="Pune, India",
                source="indeed",
                apply_url="https://in.indeed.com/viewjob?jk=123",
                description_snippet="Python APIs",
                match_score=44,
                match_tier="primary",
            )
            new_cnt, _ = db.upsert_jobs([indeed_job])
            self.assertEqual(new_cnt, 1)
            db.update_status(indeed_job.job_hash, "saved")

            # Same company + title arrives from Workday direct ATS -> upgrades source, keeps saved status
            workday_job = Job(
                title="Software Engineer - AI",
                company="Barclays",
                location="Pune, Gera Commerzone SEZ",
                source="workday",
                apply_url="https://barclays.wd3.myworkdayjobs.com/en-US/job/123",
                description_snippet="Full Barclays Workday description with Python and Docker",
                match_score=56,
                match_tier="primary",
            )
            new_cnt2, _ = db.upsert_jobs([workday_job])
            self.assertEqual(new_cnt2, 0)

            rows = db.query_jobs(tier="primary")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["source"], "workday")
            self.assertEqual(rows[0]["status"], "saved")
            self.assertIn("barclays.wd3.myworkdayjobs.com", rows[0]["apply_url"])

    def test_smartrecruiters_collector_parsing(self) -> None:
        list_payload = {
            "totalFound": 2,
            "content": [
                {
                    "id": "101",
                    "name": "Associate Software Engineer",
                    "location": {"fullLocation": "Bengaluru, , India", "remote": False},
                    "releasedDate": "2026-12-01T10:00:00Z",
                    "experienceLevel": {"label": "Entry Level"},
                },
                {
                    "id": "102",
                    "name": "Regional Sales Manager",
                    "location": {"fullLocation": "Berlin, , Germany", "remote": False},
                },
            ],
        }
        detail_payload = {
            "postingUrl": "https://jobs.smartrecruiters.com/Freshworks/101-assoc",
            "jobAd": {
                "sections": {
                    "jobDescription": {"text": "<p>Build backend services in Python &amp; SQL.</p>"},
                    "qualifications": {"text": "<p>0-2 years of experience.</p>"},
                }
            },
        }

        def fake_get(self_sess, url, **kwargs):
            resp = Mock()
            resp.status_code = 200
            resp.raise_for_status = Mock()
            if url.endswith("/postings"):
                resp.json.return_value = list_payload
            else:
                resp.json.return_value = detail_payload
            return resp

        with patch("requests.Session.get", new=fake_get):
            res = SmartRecruitersCollector().collect(
                [{"name": "Freshworks", "slug": "freshworks"}],
                preferences=self.prefs,
            )

        self.assertEqual(res.errors, [])
        self.assertEqual(len(res.jobs), 1)
        self.assertEqual(res.jobs[0].title, "Associate Software Engineer")
        self.assertEqual(res.jobs[0].location, "Bengaluru, India")
        self.assertEqual(res.jobs[0].apply_url, "https://jobs.smartrecruiters.com/Freshworks/101-assoc")
        self.assertIn("0-2 years of experience", res.jobs[0].full_description)

    def test_known_urls_skip_detail_requests(self) -> None:
        detail_calls: list[str] = []

        def fake_wd_post(self_sess, url, **kwargs):
            resp = Mock()
            resp.status_code = 200
            resp.raise_for_status = Mock()
            resp.json.return_value = {
                "total": 2,
                "jobPostings": [
                    {
                        "title": "Associate Software Engineer",
                        "locationsText": "India, Pune",
                        "externalPath": "/job/India-Pune/Assoc-SWE_1",
                    },
                    {
                        "title": "Junior Backend Engineer",
                        "locationsText": "India, Bengaluru",
                        "externalPath": "/job/India-Bengaluru/Jr-BE_2",
                    },
                ],
            }
            return resp

        def fake_wd_get(self_sess, url, **kwargs):
            detail_calls.append(url)
            resp = Mock()
            resp.status_code = 200
            resp.raise_for_status = Mock()
            resp.json.return_value = {
                "jobPostingInfo": {
                    "jobDescription": "<p>Python and Docker</p>",
                    "location": "India, Bengaluru",
                }
            }
            return resp

        from collectors.base import normalize_url

        known = {
            normalize_url(
                "https://acme.wd3.myworkdayjobs.com/en-US/Careers/job/India-Pune/Assoc-SWE_1?utm_source=test"
            )
        }
        with patch("collectors.workday.time.sleep"), patch(
            "requests.Session.post", new=fake_wd_post
        ), patch("requests.Session.get", new=fake_wd_get):
            res = WorkdayCollector().collect(
                [
                    {
                        "name": "Acme",
                        "host": "acme.wd3.myworkdayjobs.com",
                        "tenant": "acme",
                        "site": "Careers",
                    }
                ],
                preferences=self.prefs,
                known_urls=known,
            )

        self.assertEqual(len(res.jobs), 1)
        self.assertEqual(res.jobs[0].title, "Junior Backend Engineer")
        self.assertEqual(len(detail_calls), 1)
        self.assertIn("Jr-BE_2", detail_calls[0])

    def test_http_429_stops_only_rate_limited_company(self) -> None:
        def fake_wd_post(self_sess, url, **kwargs):
            resp = Mock()
            if "ratelimited" in url:
                resp.status_code = 429
                return resp
            resp.status_code = 200
            resp.raise_for_status = Mock()
            resp.json.return_value = {
                "total": 1,
                "jobPostings": [
                    {
                        "title": "Associate Software Engineer",
                        "locationsText": "India, Pune",
                        "externalPath": "/job/India-Pune/Assoc-SWE_1",
                    }
                ],
            }
            return resp

        def fake_wd_get(self_sess, url, **kwargs):
            resp = Mock()
            resp.status_code = 200
            resp.raise_for_status = Mock()
            resp.json.return_value = {
                "jobPostingInfo": {
                    "jobDescription": "<p>0-2 years Python</p>",
                    "location": "India, Pune",
                }
            }
            return resp

        targets = [
            {
                "name": "BlockedCo",
                "host": "blocked.wd3.myworkdayjobs.com",
                "tenant": "ratelimited",
                "site": "Careers",
            },
            {
                "name": "HealthyCo",
                "host": "healthy.wd3.myworkdayjobs.com",
                "tenant": "healthy",
                "site": "Careers",
            },
        ]
        with patch("collectors.workday.time.sleep"), patch(
            "requests.Session.post", new=fake_wd_post
        ), patch("requests.Session.get", new=fake_wd_get):
            res = WorkdayCollector().collect(targets, preferences=self.prefs)

        self.assertEqual(len(res.errors), 1)
        self.assertIn("429", res.errors[0])
        self.assertEqual(len(res.jobs), 1)
        self.assertEqual(res.jobs[0].company, "HealthyCo")


if __name__ == "__main__":
    unittest.main()
