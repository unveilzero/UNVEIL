"""The workflows build Docker images for checks only."""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.y*ml"))


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_workflow_can_publish_an_image(path):
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    rights = [workflow.get("permissions"), *(job.get("permissions") for job in workflow["jobs"].values())]
    for right in rights:
        assert right != "write-all"
        assert not isinstance(right, dict) or right.get("packages") != "write"
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            assert not step.get("uses", "").startswith("docker/login-action")
            for text in ("docker push", "docker login", "--push"):
                assert text not in step.get("run", "")
            if step.get("uses", "").startswith("docker/build-push-action"):
                assert step["with"].get("push", False) is False
                assert "push=true" not in step["with"].get("outputs", "")
