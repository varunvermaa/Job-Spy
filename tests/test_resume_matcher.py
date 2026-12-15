import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from collectors.base import CollectorResult, Job
from core.company_quality import CompanyQuality
from core.database import Database, backfill_job_metadata
from core.resume_matcher import extract_skills, parse_resume, score_jobs
from run_pipeline import run_pipeline
from web.app import MAX_RESUME_BYTES, app


RESUME = b"""Backend Engineer / DevOps / Application Security
Built Python and FastAPI backend microservices with REST APIs and PostgreSQL.
Deployed Docker on AWS and built CI/CD pipelines. Applied OWASP threat modeling.
Work Experience
Jan 2022 - Jan 2024
Jul 2023 - Jul 2024
Education
2016 - 2020
"""
BACKEND_DESCRIPTION = (
    "Build and operate backend microservices with REST APIs. Core stack: "
    "Python, FastAPI, PostgreSQL, Docker, AWS. Improve CI/CD and apply OWASP threat modeling. "
    "Candidates with experience building and testing robust production services "
    "can help improve deployments, monitor alerts, and collaborate with the wider product team. "
    "Help us deploy additional workloads using Kubernetes and Terraform."
)


def make_job(title, company, source, description, match_score=50, posted_at=None):
    return Job(title, company, "Bengaluru, India", source,
               f"https://example.com/{company}/{title}", full_description=description,
               match_score=match_score, posted_at=posted_at)


def pdf_resume():
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 36 740 Td (Backend Engineer: Python, Docker, FastAPI) Tj ET")
    page.replace_contents(stream)
    result = io.BytesIO()
    writer.write(result)
    return result.getvalue()


class ResumeMatcherTests(unittest.TestCase):
    def test_aliases_and_token_boundaries(self):
        found = extract_skills(
            "React.js, ReactJS, C++, cpp, C#, NodeJS, Postgres, K8s, REST\nAPIs, "
            "Azure DevOps, CICD, Mongo, MS SQL, Intune, Defender, AWS; Git."
        )
        self.assertEqual(found, ["react", "c++", "c#", "node.js", "postgresql", "kubernetes",
                                 "rest api", "azure devops", "ci/cd", "mongodb", "sql",
                                 "microsoft intune", "microsoft defender", "aws", "git"])
        self.assertEqual(extract_skills("Good experience and digital growth across AWSome, SQLish. Go to work."), [])
        self.assertEqual(extract_skills("Skills: C, Go, R, SQL, AWS, Git"), ["c", "go", "r", "sql", "aws", "git"])

    def test_role_tracks_and_overlapping_experience(self):
        profile = parse_resume("resume.txt", RESUME)
        self.assertEqual(set(profile.role_tracks), {"backend", "devops_cloud", "cybersecurity"})
        self.assertEqual(profile.estimated_yoe, 2.5)
        grad = parse_resume("resume.md", b"# Education\n2021-2025\nRecent graduate\n* Python")
        self.assertEqual(grad.estimated_yoe, 0)
        self.assertEqual(grad.extracted_skills, ["python"])

    def test_hybrid_score_favors_backend_devops_and_security(self):
        profile = parse_resume("backend.txt", RESUME)
        jobs = [
            ("backend", "Backend Engineer", BACKEND_DESCRIPTION),
            ("devops", "DevOps Engineer", "Deploy Docker workloads on AWS using CI/CD and support infrastructure releases."),
            ("security", "Application Security Engineer", "Improve OWASP threat modeling and application security for backend microservices with Docker."),
            ("unrelated", "iOS and SAP Consultant", "Build iOS apps in Swift, use UIKit and SwiftUI, support SAP and ABAP."),
        ]
        scores = {result.job_hash: result for result in score_jobs(profile, (
            {"job_hash": key, "title": title, "full_description": description,
             "description_snippet": "", "company_tier": "verified_top"}
            for key, title, description in jobs
        ))}
        for role in ("backend", "devops", "security"):
            self.assertGreater(scores[role].resume_score, scores["unrelated"].resume_score)
        self.assertIn("python", scores["backend"].matched_skills)
        self.assertIn("kubernetes", scores["backend"].missing_skills)
        self.assertNotIn("swift", scores["backend"].missing_skills)

    def test_company_classification(self):
        quality = CompanyQuality.from_config()
        for company in ("Google India Pvt. Ltd.", "Tata Consultancy Services", "Fidelity International"):
            self.assertEqual(quality.classify(company, "indeed"), "verified_top")
        for company in ("Random Staffing Pvt Ltd", "Randstad India", "Acme Talent-Solutions", "Unknown"):
            self.assertEqual(quality.classify(company, "indeed"), "low_signal")
        for source in ("greenhouse", "lever", "ashby", "workday", "smartrecruiters"):
            self.assertEqual(quality.classify("Example Labs", source), "verified_top")
        self.assertEqual(quality.classify("Independent Tech Lab", "naukri"), "standard")

    def test_legacy_migration_preserves_tracking_and_uses_snippets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            conn = sqlite3.connect(path)
            with conn:
                conn.execute("""CREATE TABLE jobs (
                    job_hash TEXT PRIMARY KEY, title TEXT, company TEXT, location TEXT, source TEXT,
                    apply_url TEXT, description_snippet TEXT, matched_skills TEXT, match_score INTEGER,
                    status TEXT, first_seen_at TEXT, posted_at TEXT
                )""")
                conn.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             ("legacy", "Backend Engineer", "Acme Staffing", "Pune", "indeed", "url",
                              "Build REST APIs with Python and FastAPI. 0–2 years required.", '["rest"]', 42,
                              "applied", "2026-01-01", "Posted Yesterday"))
            conn.close()
            db = Database(path)
            db.refresh_company_quality(CompanyQuality.from_config())
            db.save_resume_profile(parse_resume("resume.txt", RESUME))
            self.assertEqual(db.query_jobs(tier="primary"), [])
            row, = db.query_jobs(tier="primary", status="applied")
            self.assertEqual((row["location_city"], row["min_yoe"], row["max_yoe"], row["posted_at"]),
                             ("Pune", 0, 2, "2025-12-31"))
            with sqlite3.connect(path) as migrated:
                backfill_job_metadata(migrated)
            migrated.close()
            self.assertEqual(db.query_jobs(tier="primary", status="applied"), [row])
            self.assertEqual(row["status"], "applied")
            self.assertEqual(row["company_tier"], "low_signal")
            self.assertEqual(row["rule_matched_skills"], ["rest"])
            self.assertEqual(row["matched_skills"], ["rest api", "python", "fastapi"])

    def test_pipeline_rescores_new_jobs_and_excludes_agencies_from_alerts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.db"
            companies = Path(directory) / "companies.yaml"
            companies.write_text("{}", encoding="utf-8")
            db = Database(path)
            db.save_resume_profile(parse_resume("resume.txt", RESUME))
            jobs = [make_job("Backend Engineer", company, "indeed", BACKEND_DESCRIPTION)
                    for company in ("Google", "Acme Staffing")]
            with patch("run_pipeline.JobSpyCollector.collect", return_value=CollectorResult("jobspy", jobs)), \
                 patch("run_pipeline.notify_new_jobs", return_value=False) as notify:
                summary = run_pipeline(companies_path=companies, db_path=path)
            self.assertEqual(summary["resume_jobs_scored"], 2)
            self.assertEqual(summary["company_counts"], {"standard": 0, "verified_top": 1, "low_signal": 1})
            self.assertEqual([job.company for job in notify.call_args.args[0]], ["Google"])
            row, = db.query_jobs(tier="primary")
            self.assertEqual(row["company"], "Google")
            self.assertIsNotNone(row["resume_score"])


class ResumeAPITests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "jobs.db")
        patcher = patch("web.app._get_db", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        client = TestClient(app)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.backend = make_job("Backend Engineer", "Google", "indeed", BACKEND_DESCRIPTION, 20, "2026-01-01")
        self.db.upsert_jobs([
            self.backend,
            make_job("iOS Developer", "Example Direct", "lever", "Build Swift and UIKit apps.", 95, "2026-01-03"),
            make_job("Cloud Engineer", "Example Product Lab", "indeed", "AWS and Docker platform."),
            make_job("Backend Engineer", "Confidential Staffing", "indeed", BACKEND_DESCRIPTION),
        ])
        self.db.update_status(self.backend.job_hash, "saved")

    def test_pdf_upload_and_company_filter(self):
        self.assertIsNone(self.client.get("/api/resume").json())
        upload = self.client.post("/api/resume/upload", files={"file": ("resume.pdf", pdf_resume(), "application/pdf")})
        self.assertEqual(upload.status_code, 200, upload.text)
        profile = upload.json()
        self.assertEqual(profile["jobs_scored"], 4)
        self.assertEqual(profile["extracted_skills"], ["python", "docker", "fastapi"])
        self.assertEqual(profile["top_matches_preview"][0]["company"], "Google")
        self.assertNotIn("raw_text", self.client.get("/api/resume").json())
        result = self.client.get("/api/jobs?top_companies_only=true")
        self.assertEqual(result.status_code, 200, result.text)
        rows = result.json()["jobs"]
        self.assertEqual([row["company"] for row in rows], ["Google", "Example Direct"])
        self.assertTrue(all(row["company_tier"] == "verified_top" for row in rows))
        self.assertEqual(rows[0]["status"], "saved")
        self.assertIn("python", rows[0]["matched_skills"])
        self.assertTrue(rows[0]["missing_skills"])
        self.assertGreater(rows[0]["resume_score"], rows[1]["resume_score"])
        all_rows = self.client.get("/api/jobs?top_companies_only=false").json()["jobs"]
        self.assertEqual({row["company"] for row in all_rows}, {"Google", "Example Direct", "Example Product Lab"})
        for sorting in ("newest", "match_score"):
            sorted_rows = self.client.get(f"/api/jobs?top_companies_only=true&sort={sorting}").json()["jobs"]
            self.assertEqual(sorted_rows[0]["company"], "Example Direct")

    def test_edit_and_clear_resume(self):
        upload = self.client.post("/api/resume/upload", files={"file": ("resume.txt", RESUME, "text/plain")})
        self.assertEqual(upload.status_code, 200, upload.text)
        edited = self.client.patch("/api/resume/skills", json={"skills": ["FastAPI", "K8s", "Kubernetes"]})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()["extracted_skills"], ["fastapi", "kubernetes"])
        row, = self.client.get("/api/jobs?status=saved").json()["jobs"]
        self.assertEqual(row["matched_skills"], ["fastapi", "kubernetes"])
        self.assertNotIn("kubernetes", row["missing_skills"])
        self.assertEqual(self.client.delete("/api/resume").status_code, 200)
        self.assertIsNone(self.client.get("/api/resume").json())
        jobs = self.client.get("/api/jobs").json()["jobs"]
        self.assertEqual(jobs[0]["company"], "Example Direct")
        self.assertTrue(all(job["resume_score"] is None and job["matched_skills"] == [] for job in jobs))
        self.assertEqual(self.client.patch("/api/resume/skills", json={"skills": []}).status_code, 404)

    def test_invalid_replacement_leaves_active_resume(self):
        self.assertEqual(self.client.post("/api/resume/upload", files={"file": ("resume.md", RESUME)}).status_code, 200)
        for filename, content, status in (
            ("resume.pdf", b"Not a PDF", 400),
            ("resume.docx", b"unsupported file", 400),
            ("oversize.txt", b"a" * (MAX_RESUME_BYTES + 1), 413),
        ):
            upload = self.client.post("/api/resume/upload", files={"file": (filename, content)})
            self.assertEqual(upload.status_code, status, upload.text)
        self.assertEqual(self.client.get("/api/resume").json()["filename"], "resume.md")


if __name__ == "__main__":
    unittest.main()
