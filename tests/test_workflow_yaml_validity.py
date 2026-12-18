"""Regression test for a Jinja2 whitespace-control bug in the workflow templates.

Several workflow templates mix ``{% raw %}...{% endraw %}`` (to protect a real
GitHub Actions ``${{ }}`` expression from being evaluated as Jinja2) with the
project's ``trim_blocks=True`` / ``lstrip_blocks=True`` Jinja2 Environment
settings (see generator/base.py). Those settings strip the newline right
after a block tag and the whitespace right before one — which, for a block
tag sitting at the end or start of an otherwise-ordinary YAML line, silently
merged that line into its neighbor (e.g. ``env:`` landing on the same line as
the value above it, or a YAML list item losing its indentation). The bug
produced workflow files that failed to parse as YAML at all, in both the
pre-existing standalone/frontend paths and the newer shared-layer topologies.

This test generates a representative set of configs (covering every
deployment topology and the ECS/frontend feature combinations that pull in
the affected templates) and asserts every generated ``.yml`` file under
``.github/workflows/`` parses with ``yaml.safe_load`` without raising.
"""

import pathlib
import tempfile

import pytest
import yaml

from terraform_builder.generator import generate_all
from terraform_builder.models import ProjectConfig


def _generate(tmp_path, name, **kwargs) -> pathlib.Path:
    out = tmp_path / name
    cfg = ProjectConfig(project_name=name, output_dir=str(out), **kwargs)
    generate_all(cfg)
    return out


class TestWorkflowYamlValidity:
    @pytest.fixture
    def outputs(self, tmp_path):
        return {
            "standalone-ecs": _generate(tmp_path, "standalone-ecs", include_ecs=True),
            "standalone-frontend-ecs": _generate(
                tmp_path,
                "standalone-frontend-ecs",
                include_frontend=True,
                include_ecs=True,
            ),
            "shared-base-layer": _generate(
                tmp_path,
                "platform-infrastructure",
                deployment_topology="shared_base_layer",
            ),
            "service-on-shared-layer": _generate(
                tmp_path,
                "billing-service",
                deployment_topology="service_on_shared_layer",
                shared_state={"bucket": "shared-state-bucket"},
                service_db_name="billing",
            ),
        }

    def test_every_generated_workflow_is_valid_yaml(self, outputs):
        failures = []
        checked = 0
        for label, out_dir in outputs.items():
            workflow_dir = out_dir / ".github" / "workflows"
            assert workflow_dir.is_dir(), f"{label}: no workflows generated"
            for f in sorted(workflow_dir.glob("*.yml")):
                checked += 1
                try:
                    yaml.safe_load(f.read_text())
                except yaml.YAMLError as e:
                    failures.append(f"{label}/{f.name}: {e}")
        assert checked > 0, "no workflow files were found to validate"
        assert not failures, "invalid YAML generated:\n" + "\n".join(failures)

    def test_no_nested_dollar_brace_expressions(self, outputs):
        # Guards against a second-order collision: if a config value itself
        # contains "${{ ... }}" text (as a Backstage scaffolder token like
        # "${{ values.name }}" would, if ever spliced into one of these
        # templates again) while it's already inside an open real GitHub
        # Actions expression, the result is a single
        # "${{ ... ${{ ... }} ... }}" span that neither Backstage's Nunjucks
        # pass nor GitHub Actions itself can parse correctly. Two separate,
        # sibling "${{ a }} ${{ b }}" expressions on one line are normal and
        # fine - only a truly nested (unclosed-when-the-next-one-opens) span
        # is a bug, so this tracks open/close depth rather than just
        # counting occurrences per line.
        failures = []
        for label, out_dir in outputs.items():
            workflow_dir = out_dir / ".github" / "workflows"
            for f in sorted(workflow_dir.glob("*.yml")):
                text = f.read_text()
                depth = 0
                i = 0
                while i < len(text):
                    if text.startswith("${{", i):
                        depth += 1
                        if depth > 1:
                            lineno = text.count("\n", 0, i) + 1
                            failures.append(f"{label}/{f.name}:{lineno}")
                        i += 3
                    elif text.startswith("}}", i) and depth > 0:
                        depth -= 1
                        i += 2
                    else:
                        i += 1
        assert not failures, "nested ${{ }} expression(s) found:\n" + "\n".join(
            failures
        )

    def test_ecs_image_repository_and_service_name_not_mangled(self, outputs):
        # Specifically guards the two sites in 2-backend-build-and-push.yml
        # that depend on config.project_name: a dangling trim_blocks bug here
        # previously merged these lines with "steps:" / the next step entirely.
        text = (
            outputs["standalone-ecs"]
            / ".github"
            / "workflows"
            / "2-backend-build-and-push.yml"
        ).read_text()
        parsed = yaml.safe_load(text)
        env = parsed["jobs"]["build-and-push"]["env"]
        # The repo name comes from the real github.event.repository.name
        # context at runtime (not a static config.project_name splice), so
        # just check the expression is well-formed and single (no nested
        # ${{ }}), and that it references the real context.
        assert env["IMAGE_REPOSITORY"].count("${{") == 1
        assert "github.event.repository.name" in env["IMAGE_REPOSITORY"]
        # "steps:" must have survived as the job's own key, not been swallowed
        # into the IMAGE_REPOSITORY value.
        assert "steps" in parsed["jobs"]["build-and-push"]

    def test_ecr_tags_block_keeps_its_indentation(self, outputs):
        # Guards the lstrip_blocks bug: a leading-whitespace + {% raw %} tag
        # line previously lost its indentation, de-indenting the `tags: |`
        # block scalar's content out from under its key.
        text = (
            outputs["standalone-ecs"]
            / ".github"
            / "workflows"
            / "2-backend-build-and-push.yml"
        ).read_text()
        parsed = yaml.safe_load(text)
        steps = parsed["jobs"]["build-and-push"]["steps"]
        build_step = next(s for s in steps if s.get("name") == "Build and push image")
        tags = build_step["with"]["tags"]
        assert "ecr-login" in tags
        assert ":latest" in tags
