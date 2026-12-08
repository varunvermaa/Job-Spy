"""Unit tests for strict entry-level filtering, experience parsing, and location rules."""

import unittest

from collectors.base import Job
from core.filter_ranker import (
    exceeds_max_experience,
    filter_and_rank,
    is_location_eligible,
    load_preferences,
)


class FilterRankerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prefs = load_preferences("config/preferences.yaml")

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
        self.assertFalse(is_location_eligible("Remote", locs))

        self.assertTrue(is_location_eligible("Remote - India", locs))
        self.assertTrue(is_location_eligible("Remote, Global", locs))
        self.assertTrue(is_location_eligible("Remote (APAC)", locs))
        self.assertTrue(is_location_eligible("Bengaluru, India", locs))
        self.assertTrue(is_location_eligible("Pune", locs))

    def test_title_exclusions_and_entry_level_boost(self) -> None:
        jobs = [
            Job(
                title="Associate Software Engineer (0-2 Years)",
                company="GoodCo",
                location="Bengaluru, India",
                source="workday",
                apply_url="https://example.com/good-1",
                full_description="0-2 years experience. Python, Docker, Linux, SQL, Git.",
            ),
            Job(
                title="Software Engineer",
                company="PlainCo",
                location="Hyderabad, India",
                source="greenhouse",
                apply_url="https://example.com/good-2",
                full_description="Python, Docker, Linux, SQL, Git.",
            ),
            Job(
                title="SDE-2 Backend Engineer",
                company="MidCo",
                location="Bengaluru, India",
                source="greenhouse",
                apply_url="https://example.com/bad-1",
                full_description="Python, Docker",
            ),
            Job(
                title="Software Engineer II",
                company="MidCo",
                location="Pune, India",
                source="greenhouse",
                apply_url="https://example.com/bad-2",
                full_description="Python, Docker",
            ),
            Job(
                title="L4 Backend Engineer",
                company="BigCo",
                location="Remote - US",
                source="ashby",
                apply_url="https://example.com/bad-3",
                full_description="Python",
            ),
            Job(
                title="Full Stack Engineer, AVP",
                company="BankCo",
                location="Bengaluru, India",
                source="indeed",
                apply_url="https://example.com/bad-3b",
                full_description="Python, React",
            ),
            Job(
                title="Software Engineer",
                company="ExpCo",
                location="Bengaluru, India",
                source="lever",
                apply_url="https://example.com/bad-4",
                full_description="Looking for 4+ years of Python and AWS.",
            ),
        ]

        ranked = filter_and_rank(jobs, self.prefs)
        titles = [j.title for j in ranked]
        self.assertEqual(
            titles,
            ["Associate Software Engineer (0-2 Years)", "Software Engineer"],
        )
        # Associate role gets +20 entry-level boost over identical skills
        self.assertEqual(ranked[0].match_score - ranked[1].match_score, 20)


if __name__ == "__main__":
    unittest.main()
