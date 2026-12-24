from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _jobs(workflow: str) -> dict:
    return yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]


def test_pages_writers_queue_instead_of_cancelling_each_other():
    for job in (_jobs("ci.yml")["allure"], _jobs("docs.yml")["deploy"]):
        assert job["concurrency"] == {"group": "github-pages", "queue": "max"}


def test_only_the_report_job_waits_for_pages():
    jobs = _jobs("ci.yml")

    assert "continue-on-error" not in jobs["allure"]
    assert [name for name, job in jobs.items() if "concurrency" in job] == ["allure"]


def test_report_is_built_from_the_primary_build_results():
    jobs = _jobs("ci.yml")

    def artifact(job: str, action: str) -> dict:
        return next(
            step["with"]
            for step in jobs[job]["steps"]
            if step.get("uses", "").startswith(action) and step["with"]["name"] == "allure-results"
        )

    uploaded = artifact("primary-build", "actions/upload-artifact@")
    downloaded = artifact("allure", "actions/download-artifact@")
    assert jobs["allure"]["needs"] == "primary-build"
    assert uploaded["path"] == downloaded["path"] == "allure-results"
