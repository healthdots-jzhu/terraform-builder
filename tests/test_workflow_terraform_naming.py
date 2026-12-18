"""The deploy workflow and the Terraform must agree on resource names.

2-backend-build-and-push.yml pushes to an ECR repository and restarts an ECS
service by *name*, computed with GitHub Actions ``format()`` expressions; the
Terraform creates those resources with HCL interpolations. Nothing ties the
two together except these strings, and they had drifted (``-api`` vs ``-app``
for ECR, and a doubled project name in the ECS service name), so the image
went to a repository ECS never pulled from and the restart targeted a service
that didn't exist. This test evaluates both sides for a sample project and
compares the results.
"""

import re

import pytest
import yaml

from terraform_builder.generator import generate_all
from terraform_builder.models import ProjectConfig

PROJECT = "billing-service"
ENV = "staging"


def _split_args(s: str) -> list[str]:
    args, depth, quote, cur = [], 0, False, ""
    for ch in s:
        if ch == "'":
            quote = not quote
        elif not quote and ch == "(":
            depth += 1
        elif not quote and ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and not quote:
            args.append(cur.strip())
            cur = ""
        else:
            cur += ch
    args.append(cur.strip())
    return args


def _eval_gha(expr: str) -> str:
    """Evaluate the small subset of GHA expressions these names use."""
    m = re.fullmatch(r"\$\{\{\s*format\((.*)\)\s*\}\}", expr.strip())
    assert m, f"unexpected expression shape: {expr}"
    fmt, *args = _split_args(m.group(1))
    values = []
    for a in args:
        if a == "vars.PROJECT_NAME":
            values.append(PROJECT)
        elif a == "env.ENVIRONMENT" or "github.event.inputs.environment" in a:
            values.append(ENV)  # push/default path resolves to the default env
        else:
            pytest.fail(f"unhandled format() argument: {a}")
    out = fmt.strip("'")
    for i, v in enumerate(values):
        out = out.replace("{" + str(i) + "}", v)
    return out


def _eval_hcl(s: str) -> str:
    name_prefix = f"{PROJECT}-{ENV}"
    return (
        s.replace("${var.environment}", ENV)
        .replace("${var.project_name}", PROJECT)
        .replace("${local.name_prefix}", name_prefix)
    )


@pytest.fixture(params=["standalone", "service_on_shared_layer"])
def generated(request, tmp_path):
    kwargs = {"include_ecs": True}
    if request.param == "service_on_shared_layer":
        kwargs.update(
            deployment_topology="service_on_shared_layer",
            shared_state={"bucket": "shared-state-bucket"},
            service_db_name="billing",
        )
    cfg = ProjectConfig(
        project_name=PROJECT, environments=[ENV], output_dir=str(tmp_path), **kwargs
    )
    generate_all(cfg)
    return tmp_path


def _tf_name(tf_text: str, resource: str) -> str:
    m = re.search(rf'resource "{resource}" "\w+" \{{\s*\n\s*name\s*=\s*"([^"]+)"', tf_text)
    assert m, f"{resource} not found"
    return _eval_hcl(m.group(1))


def test_workflow_names_match_terraform(generated):
    tf = "\n".join(p.read_text() for p in (generated / "terraform").glob("*.tf"))
    wf = yaml.safe_load(
        (generated / ".github/workflows/2-backend-build-and-push.yml").read_text()
    )
    job = wf["jobs"]["build-and-push"]
    deploy_env = next(s["env"] for s in job["steps"] if "SERVICE_NAME" in s.get("env", {}))

    assert _eval_gha(job["env"]["IMAGE_REPOSITORY"]) == _tf_name(tf, "aws_ecr_repository")
    assert _eval_gha(deploy_env["SERVICE_NAME"]) == _tf_name(tf, "aws_ecs_service")
    assert _eval_gha(deploy_env["CLUSTER_NAME"]) == _tf_name(tf, "aws_ecs_cluster")
