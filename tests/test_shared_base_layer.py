"""Tests for the shared base layer / service-on-shared-layer deployment topology.

See models/__init__.py's DeploymentTopology docstring for the three modes.
These tests focus on: (1) the model validation that makes the new topology
safe to misuse (missing required fields fail fast, in Python, before Jinja
ever sees them), (2) that dependent per-service toggles are forced into the
right shape for each topology, and (3) that both new topologies render to
syntactically complete Terraform with no leftover references to resources
that topology doesn't create.
"""

import pytest

from terraform_builder.models import DeploymentTopology, ProjectConfig
from terraform_builder.generator.base import render_template


class TestTopologyValidation:
    def test_standalone_is_default(self):
        cfg = ProjectConfig()
        assert cfg.deployment_topology == DeploymentTopology.STANDALONE

    def test_service_on_shared_layer_requires_state_bucket(self):
        with pytest.raises(ValueError, match="shared_state.bucket"):
            ProjectConfig(
                deployment_topology=DeploymentTopology.SERVICE_ON_SHARED_LAYER,
                service_db_name="billing",
            )

    def test_service_on_shared_layer_requires_service_db_name(self):
        with pytest.raises(ValueError, match="service_db_name"):
            ProjectConfig(
                deployment_topology=DeploymentTopology.SERVICE_ON_SHARED_LAYER,
                shared_state={"bucket": "tfstate-bucket"},
            )

    def test_service_on_shared_layer_valid_config(self):
        cfg = ProjectConfig(
            deployment_topology=DeploymentTopology.SERVICE_ON_SHARED_LAYER,
            shared_state={"bucket": "tfstate-bucket"},
            service_db_name="billing",
        )
        assert cfg.deployment_topology == DeploymentTopology.SERVICE_ON_SHARED_LAYER


class TestTopologyForcesTogglesOff:
    def test_shared_base_layer_disables_per_service_toggles(self):
        cfg = ProjectConfig(
            deployment_topology=DeploymentTopology.SHARED_BASE_LAYER,
            include_ecs=True,
            include_route53=True,
            include_ec2_bastion=True,
            include_s3_frontend=True,
        )
        assert cfg.include_ecs is False
        assert cfg.include_alb is False
        assert cfg.include_route53 is False
        assert cfg.include_ec2_bastion is False
        assert cfg.include_s3_frontend is False
        assert cfg.include_cloudfront is False
        # ... but the layer's own concerns stay on
        assert cfg.include_vpc is True
        assert cfg.include_kms is True
        assert cfg.include_secrets_manager is True
        # Aurora replaces the single-instance RDS block, so include_rds is off
        assert cfg.include_rds is False

    def test_service_on_shared_layer_disables_network_db_kms_creation(self):
        cfg = ProjectConfig(
            deployment_topology=DeploymentTopology.SERVICE_ON_SHARED_LAYER,
            shared_state={"bucket": "tfstate-bucket"},
            service_db_name="billing",
            include_vpc=True,
            include_rds=True,
            include_kms=True,
        )
        assert cfg.include_vpc is False
        assert cfg.include_rds is False
        assert cfg.include_kms is False
        # ECS/ALB are still this service's own concern
        assert cfg.include_ecs is True
        assert cfg.include_alb is True


class TestTopologyRendering:
    """Render every topology's main/variables/outputs/ecs templates and check
    that no reference dangles — i.e. that any `aws_vpc.main`/`aws_subnet.*`/
    `aws_kms_key.main`/`data.aws_secretsmanager_secret.postgres` reference
    only appears in files where the corresponding resource is also declared.
    """

    def _rendered(self, config):
        return {
            "main.tf": render_template("terraform", "main.tf.j2", config),
            "variables.tf": render_template("terraform", "variables.tf.j2", config),
            "outputs.tf": render_template("terraform", "outputs.tf.j2", config),
            "ecs.tf": render_template("terraform", "ecs.tf.j2", config),
        }

    def test_shared_base_layer_renders_aurora_and_oidc_provider(self):
        cfg = ProjectConfig(
            project_name="platform",
            deployment_topology=DeploymentTopology.SHARED_BASE_LAYER,
        )
        rendered = self._rendered(cfg)
        assert 'resource "aws_rds_cluster" "shared"' in rendered["main.tf"]
        assert 'resource "aws_iam_openid_connect_provider" "github_actions"' in rendered["main.tf"]
        assert 'resource "aws_s3_bucket" "shared"' in rendered["main.tf"]
        assert 'output "aurora_cluster_endpoint"' in rendered["outputs.tf"]
        # Shared layer runs no application compute
        assert rendered["ecs.tf"].strip() == ""

    def test_service_on_shared_layer_has_no_dangling_vpc_or_subnet_refs(self):
        cfg = ProjectConfig(
            project_name="billing-service",
            deployment_topology=DeploymentTopology.SERVICE_ON_SHARED_LAYER,
            shared_state={"bucket": "tfstate-bucket"},
            service_db_name="billing",
        )
        rendered = self._rendered(cfg)
        for name, content in rendered.items():
            assert "aws_vpc.main" not in content, f"{name} still references aws_vpc.main"
            assert "aws_subnet.public" not in content, f"{name} still references aws_subnet.public"
            assert "aws_subnet.private" not in content, f"{name} still references aws_subnet.private"
            assert "aws_kms_key.main" not in content, f"{name} still references aws_kms_key.main"
            assert (
                "data.aws_secretsmanager_secret.postgres" not in content
            ), f"{name} still references the standalone postgres secret lookup"
        assert "data.terraform_remote_state.shared" in rendered["main.tf"]
        assert 'resource "aws_secretsmanager_secret" "service_db"' in rendered["ecs.tf"]
        assert 'resource "aws_security_group_rule" "aurora_from_this_service"' in rendered["ecs.tf"]

    def test_standalone_topology_unchanged(self):
        """Regression guard: the pre-existing standalone topology must still
        create its own VPC/RDS exactly as before this change."""
        cfg = ProjectConfig(project_name="standalone-app")
        rendered = self._rendered(cfg)
        assert 'resource "aws_vpc" "main"' in rendered["main.tf"]
        assert 'resource "aws_db_instance" "postgres"' in rendered["main.tf"]
        assert "data.terraform_remote_state.shared" not in rendered["main.tf"]
        assert 'resource "aws_rds_cluster"' not in rendered["main.tf"]

    def test_ci_aws_oidc_falls_back_to_lookup_when_arn_not_provided(self):
        cfg = ProjectConfig()
        content = render_template("terraform/ci_aws_oidc", "main.tf.j2", cfg)
        assert 'data "aws_iam_openid_connect_provider" "github"' in content
        assert "count = var.existing_oidc_provider_arn ==" in content
