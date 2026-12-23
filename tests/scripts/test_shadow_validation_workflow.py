from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "shadow-validation.yml"
BUILDX_ACTION = "docker/setup-buildx-action@bb05f3f5519dd87d3ba754cc423b652a5edd6d2c"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _image_steps() -> list[dict]:
    return _workflow()["jobs"]["image"]["steps"]


def test_buildx_setup_retries_once_on_registry_pull_failures() -> None:
    steps = _image_steps()
    first_index, first = next(
        (index, step)
        for index, step in enumerate(steps)
        if step.get("name") == "Set up Docker Buildx"
    )
    retry_index, retry = next(
        (index, step)
        for index, step in enumerate(steps)
        if step.get("name") == "Set up Docker Buildx (retry)"
    )

    assert first == {
        "name": "Set up Docker Buildx",
        "id": "buildx",
        "continue-on-error": True,
        "uses": BUILDX_ACTION,
    }
    assert retry == {
        "name": "Set up Docker Buildx (retry)",
        "if": "steps.buildx.outcome == 'failure'",
        "uses": BUILDX_ACTION,
    }
    assert retry_index == first_index + 1
    assert sum(step.get("uses") == BUILDX_ACTION for step in steps) == 2


def test_build_starts_after_the_retry_attempt() -> None:
    names = [step.get("name") for step in _image_steps()]

    assert names.index("Set up Docker Buildx (retry)") < names.index("Build deployed architecture")


def test_shadow_aggregate_still_requires_every_lane_to_succeed() -> None:
    aggregate = _workflow()["jobs"]["shadow"]
    _index, step = next(
        (index, step)
        for index, step in enumerate(aggregate["steps"])
        if step.get("name") == "Require all shadow lanes"
    )

    assert aggregate["needs"] == ["policy", "image"]
    assert aggregate["if"] == "always()"
    assert step["env"] == {
        "POLICY": "${{ needs.policy.result }}",
        "IMAGE": "${{ needs.image.result }}",
    }
    assert 'test "$POLICY" = success' in step["run"]
    assert 'test "$IMAGE" = success' in step["run"]
