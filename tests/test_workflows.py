from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def test_ci_does_not_wait_for_pages():
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))

    assert "concurrency" not in ci
    assert all("concurrency" not in job for job in ci["jobs"].values())
    steps = ci["jobs"]["primary-build"]["steps"]
    assert any(
        step.get("uses", "").startswith("actions/upload-artifact@")
        and step["with"]["name"] == "allure-results"
        and step["with"]["path"] == "allure-results"
        for step in steps
    )
    assert all(
        not step.get("uses", "").startswith(
            ("andgineer/allure-report@", "peaceiris/actions-gh-pages@")
        )
        for step in steps
    )


def test_allure_deploy_uses_the_triggering_ci_run():
    report = yaml.safe_load((WORKFLOWS / "allure.yml").read_text(encoding="utf-8"))

    assert report["on"]["workflow_run"] == {
        "workflows": ["CI"],
        "types": ["completed"],
        "branches": ["master", "main"],
    }
    deploy = report["jobs"]["deploy"]
    assert deploy["concurrency"]["group"] == "github-pages"
    assert "github.event.workflow_run.event == 'push'" in deploy["if"]
    assert (
        "github.event.workflow_run.head_repository.full_name == github.repository" in deploy["if"]
    )
    steps = deploy["steps"]
    assert any(
        step.get("uses", "").startswith("actions/checkout@")
        and step["with"]["ref"] == "${{ github.event.workflow_run.head_sha }}"
        for step in steps
    )
    download = next(
        step["with"]
        for step in steps
        if step.get("uses", "").startswith("actions/download-artifact@")
    )
    assert download == {
        "name": "allure-results",
        "path": "allure-results",
        "github-token": "${{ github.token }}",
        "run-id": "${{ github.event.workflow_run.id }}",
    }
