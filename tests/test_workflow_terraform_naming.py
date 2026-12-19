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


def _shared_service(tmp_path, **ecs):
    cfg = ProjectConfig(
        project_name=PROJECT,
        environments=[ENV],
        backend_framework="dotnet",
        deployment_topology="service_on_shared_layer",
        include_ecs=True,
        shared_state={"bucket": "shared-state-bucket"},
        service_db_name="billing",
        ecs=ecs,
        output_dir=str(tmp_path),
    )
    generate_all(cfg)
    return (tmp_path / "terraform" / "ecs.tf").read_text()


def test_shared_layer_service_gets_a_usable_connection_string(tmp_path):
    ecs = _shared_service(
        tmp_path,
        connection_string_env_name="ConnectionStrings__BillingServiceDb",
        include_github_models_token=False,
    )
    # The container gets one JSON key of the secret, under the name the app reads...
    assert 'name      = "ConnectionStrings__BillingServiceDb"' in ecs
    assert '"${aws_secretsmanager_secret.service_db.arn}:connection_string::"' in ecs
    # ...that key is an Npgsql connection string, not the whole JSON blob...
    assert 'connection_string = "Host=${local.aurora_cluster_endpoint};' in ecs
    # ...the execution role can decrypt it with the shared CMK...
    assert '"kms:Decrypt"' in ecs and "Resource = [local.kms_key_arn]" in ecs
    # ...and the secrets block is actually attached to the container.
    assert "secrets = local.container_secrets" in ecs
    # Opting out of the GitHub Models token removes the lookup that would fail plan.
    assert "github_token" not in ecs


def test_github_models_token_still_on_by_default(tmp_path):
    assert "data.aws_secretsmanager_secret.github_token.arn" in _shared_service(tmp_path)


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(include_ecs=True),
        dict(include_ecs=True, include_ssm=True),
        dict(deployment_topology="shared_base_layer"),
        dict(
            deployment_topology="service_on_shared_layer",
            include_ecs=True,
            shared_state={"bucket": "b"},
            service_db_name="billing",
        ),
    ],
)
def test_every_used_provider_is_pinned(kwargs, tmp_path):
    # A random_* resource without a pinned hashicorp/random entry still plans
    # (implicit provider lookup), but unpinned — the service_on_shared_layer
    # topology used random_password with no required_providers entry.
    generate_all(ProjectConfig(project_name=PROJECT, output_dir=str(tmp_path), **kwargs))
    tf = "\n".join(p.read_text() for p in (tmp_path / "terraform").glob("*.tf"))
    if re.search(r'resource "random_', tf):
        assert 'source  = "hashicorp/random"' in tf


def test_db_bootstrap_workflow_names_match_terraform(tmp_path):
    cfg = ProjectConfig(
        project_name=PROJECT,
        environments=[ENV],
        deployment_topology="service_on_shared_layer",
        include_ecs=True,
        shared_state={"bucket": "b"},
        service_db_name="billing",
        output_dir=str(tmp_path),
    )
    generate_all(cfg)
    tf = "\n".join(p.read_text() for p in (tmp_path / "terraform").glob("*.tf"))
    wf = yaml.safe_load(
        (tmp_path / ".github/workflows/1.1-bootstrap-service-db.yml").read_text()
    )
    env = wf["jobs"]["bootstrap"]["env"]
    family = re.search(r'resource "aws_ecs_task_definition" "db_bootstrap" \{\s*\n\s*family\s*=\s*"([^"]+)"', tf)
    assert _eval_gha(env["TASK_FAMILY"]) == _eval_hcl(family.group(1))
    assert _eval_gha(env["SERVICE_NAME"]) == _tf_name(tf, "aws_ecs_service")
    assert _eval_gha(env["CLUSTER_NAME"]) == _tf_name(tf, "aws_ecs_cluster")


def test_db_bootstrap_only_for_shared_layer_services(tmp_path):
    generate_all(ProjectConfig(project_name=PROJECT, include_ecs=True, output_dir=str(tmp_path)))
    assert not (tmp_path / ".github/workflows/1.1-bootstrap-service-db.yml").exists()
    assert "db_bootstrap" not in (tmp_path / "terraform/ecs.tf").read_text()


def test_each_environment_gets_its_own_database_and_role(tmp_path):
    ecs = _shared_service(tmp_path)
    assert 'service_db_username = "${replace(var.project_name, "-", "_")}_${local.service_db_env}_app"' in ecs
    assert 'service_db_database = "${var.service_db_name}_${local.service_db_env}"' in ecs
    assert "Database=${local.service_db_database}" in ecs
