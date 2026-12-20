"""Pydantic configuration models for terraform-builder."""

from __future__ import annotations

import re
from enum import Enum
from typing import Optional, Union

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


class BackendFramework(str, Enum):
    DOTNET = "dotnet"
    NODEJS = "nodejs"
    PYTHON = "python"
    GO = "go"


class FrontendFramework(str, Enum):
    REACT = "react"
    VUE = "vue"
    ANGULAR = "angular"
    PLAIN = "plain"


class VpcConfig(BaseModel):
    vpc_cidr: str = "10.0.0.0/16"
    public_subnet_cidr: str = "10.0.0.0/20"
    public_2b_cidr: str = "10.0.16.0/24"
    private_subnet_cidr: str = "10.0.128.0/20"
    private_2a_cidr: str = "10.0.144.0/20"
    private_2b_cidr: str = "10.0.160.0/20"


class RdsConfig(BaseModel):
    instance_class: str = "db.t4g.micro"
    allocated_storage: int = 20
    postgres_version: str = "16"
    database_name: str = "appdb"
    username: str = "postgres"
    storage_type: str = "gp2"
    skip_final_snapshot: bool = True
    backup_retention_period: int = 7
    multi_az: bool = False


class EcsConfig(BaseModel):
    task_cpu: str = "256"
    task_memory: str = "512"
    desired_count: int = 1
    # An int, or — for Backstage skeletons (output_escaping: backstage) — a
    # Backstage scaffolder token such as "${{ values.port }}", which is emitted
    # bare wherever a number goes and becomes one when Backstage renders it.
    container_port: Union[int, str] = 80
    health_check_path: str = "/api/v1/health"
    # Env var the database connection string is injected as. The default
    # binds to ConnectionStrings:Postgres in ASP.NET configuration; set it to
    # whatever name the app actually reads.
    connection_string_env_name: str = "ConnectionStrings__Postgres"
    # Inject a GitHub Models API token (secret "<project>-<env>-github-models-token",
    # which must already exist) as GitHubModels__ApiToken. Only apps that call
    # GitHub Models need it; Terraform plan fails if it's on and the secret is missing.
    include_github_models_token: bool = True

    @field_validator("container_port")
    @classmethod
    def _port_int_or_backstage_token(cls, v):
        if isinstance(v, str):
            from terraform_builder.generator.escaping import BACKSTAGE_TOKEN

            if v.strip().isdigit():
                return int(v)
            if not BACKSTAGE_TOKEN.fullmatch(v.strip()):
                raise ValueError(
                    "container_port must be an integer or a Backstage scaffolder "
                    f"token like '${{{{ values.port }}}}', got {v!r}"
                )
            return v.strip()
        return v


class DnsConfig(BaseModel):
    route53_zone_name: str = ""
    api_subdomain: str = "api"


class Ec2Config(BaseModel):
    instance_type: str = "t4g.micro"


class SchedulerConfig(BaseModel):
    stop_cron: str = "cron(0 5 * * ? *)"
    start_cron: str = "cron(0 14 ? * MON-FRI *)"


class OutputEscaping(str, Enum):
    """How generated files are escaped for whatever consumes them next.

    NONE: files are final output, used as-is (the default).
    BACKSTAGE: files are Backstage software-template skeleton files. Every
        GitHub Actions ``${{ }}`` expression (and any stray ``{%``/``{#``) is
        wrapped in ``{% raw %}`` so Backstage's ``fetch:template`` copies it
        literally, while ``${{ values.* }}`` scaffolder tokens passed in through
        config fields stay live. See generator/escaping.py.
    """

    NONE = "none"
    BACKSTAGE = "backstage"


class DeploymentTopology(str, Enum):
    """How this project's Terraform relates to a shared base layer.

    STANDALONE: unchanged pre-existing behavior — this project creates its own
        VPC, RDS instance, KMS key, etc. Nothing is shared with any other project.
    SHARED_BASE_LAYER: this project *is* the shared layer — the account-wide
        network, Aurora cluster, shared bucket, KMS key and GitHub OIDC provider
        that multiple SERVICE_ON_SHARED_LAYER projects will reference. Applied
        once per account/environment, by nobody's CI pipeline but a human's.
    SERVICE_ON_SHARED_LAYER: a per-service project that reads the shared layer's
        outputs via `terraform_remote_state` instead of creating its own network,
        database cluster, encryption key or OIDC provider. It still creates its
        own ECS service, ALB, IAM role, secrets and log group.
    """

    STANDALONE = "standalone"
    SHARED_BASE_LAYER = "shared_base_layer"
    SERVICE_ON_SHARED_LAYER = "service_on_shared_layer"


class AuroraConfig(BaseModel):
    """Aurora PostgreSQL cluster settings — only rendered when
    deployment_topology == shared_base_layer. Replaces the single-instance
    RdsConfig for the shared layer, since a shared cluster that multiple
    services connect to is a materially different shape (cluster + N
    instances, not one instance)."""

    engine_version: str = "16.4"
    instance_class: str = "db.t4g.medium"
    instance_count: int = 2
    database_name: str = "shared"
    username: str = "postgres"
    backup_retention_period: int = 7
    deletion_protection: bool = True


class SharedLayerConfig(BaseModel):
    """Settings specific to generating the shared base layer itself
    (deployment_topology == shared_base_layer)."""

    shared_bucket_name: str = ""  # defaults to "{project_name}-shared" when empty
    # Set to create the account's shared EventBridge bus (e.g.
    # "healthdots-platform") and output its name/ARN for services to use.
    # Empty = no bus (unchanged output).
    event_bus_name: str = ""


_EVENT_TYPE = re.compile(r"^[a-z0-9]+(\.[a-z0-9_-]+)+\.v[0-9]+$")


class EventsConfig(BaseModel):
    """A service_on_shared_layer service's use of the shared event bus.

    publishes: the task role may PutEvents to the shared bus.
    subscribes_to: CloudEvents types (e.g. "platform.carrier.changed.v1") this
        service consumes. Non-empty generates its own SQS queue + dead-letter
        queue, an EventBridge rule on the shared bus selecting those types,
        and receive permissions. The container gets Messaging__* settings
        for libs/messaging's AwsEventBridge transport either way."""

    publishes: bool = False
    subscribes_to: list[str] = Field(default_factory=list)

    @field_validator("subscribes_to")
    @classmethod
    def _event_types_are_versioned_names(cls, v: list[str]) -> list[str]:
        for t in v:
            if not _EVENT_TYPE.fullmatch(t):
                raise ValueError(
                    f"event type {t!r} must look like '<domain>.<entity>.<event>.v<n>', "
                    "e.g. 'platform.carrier.changed.v1'"
                )
        if len(set(v)) != len(v):
            raise ValueError("subscribes_to lists an event type twice")
        return v

    @property
    def enabled(self) -> bool:
        return self.publishes or bool(self.subscribes_to)


class SharedStateConfig(BaseModel):
    """Where a service-mode project finds the shared base layer's Terraform
    state (deployment_topology == service_on_shared_layer). This is themselves
    just backend.tf-style S3 coordinates, re-used as a `terraform_remote_state`
    data source rather than a `terraform { backend }` block, since a service
    needs to *read* the shared layer's outputs, not store its own state there."""

    bucket: str = ""
    key: str = "shared-base-layer/terraform.tfstate"
    region: str = ""  # defaults to aws_region when empty


class ProjectConfig(BaseModel):
    """Root configuration model capturing all wizard responses."""

    # Project basics
    project_name: str = "myproject"
    aws_region: str = "us-east-1"
    environments: list[str] = Field(default_factory=lambda: ["staging", "beta", "prod"])
    default_environment: str = "beta"

    # Backend
    backend_framework: BackendFramework = BackendFramework.DOTNET
    backend_app_path: str = "APIs/App"
    path_base_pattern: str = "/{project}-{env}/api"

    # Frontend
    include_frontend: bool = False
    frontend_framework: Optional[FrontendFramework] = None
    frontend_path: str = "frontend"

    # --- AWS service toggles ---
    include_vpc: bool = True  # always on
    include_rds: bool = True
    include_ecs: bool = True
    include_alb: bool = True
    include_route53: bool = False
    include_ecr: bool = True
    include_s3_frontend: bool = False
    include_cloudfront: bool = False
    include_kms: bool = True
    include_secrets_manager: bool = True
    include_ssm: bool = True
    include_cognito: bool = False
    include_dynamodb_cache: bool = False
    include_scheduler: bool = False
    include_ec2_bastion: bool = False

    # Sub-configs
    vpc: VpcConfig = Field(default_factory=VpcConfig)
    rds: RdsConfig = Field(default_factory=RdsConfig)
    ecs: EcsConfig = Field(default_factory=EcsConfig)
    dns: DnsConfig = Field(default_factory=DnsConfig)
    ec2: Ec2Config = Field(default_factory=Ec2Config)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)

    # --- Shared base layer topology (see DeploymentTopology docstring) ---
    deployment_topology: DeploymentTopology = DeploymentTopology.STANDALONE
    aurora: AuroraConfig = Field(default_factory=AuroraConfig)
    shared_layer: SharedLayerConfig = Field(default_factory=SharedLayerConfig)
    shared_state: SharedStateConfig = Field(default_factory=SharedStateConfig)
    service_db_name: str = ""  # logical database/schema in the shared Aurora cluster
    events: EventsConfig = Field(default_factory=EventsConfig)  # service_on_shared_layer only
    # (service_on_shared_layer only)

    # Output
    output_dir: str = "."
    output_escaping: OutputEscaping = OutputEscaping.NONE

    @model_validator(mode="after")
    def resolve_dependencies(self) -> "ProjectConfig":
        """Auto-enable services implied by other selections."""
        if self.deployment_topology == DeploymentTopology.SHARED_BASE_LAYER:
            # The shared layer only produces network + Aurora + bucket + KMS +
            # OIDC provider. It never runs application compute, so every
            # per-service toggle is forced off regardless of what was passed in.
            self.include_vpc = True
            self.include_rds = False  # Aurora is modeled separately — see AuroraConfig
            self.include_kms = True
            self.include_secrets_manager = True  # holds the Aurora master secret
            self.include_ecs = False
            self.include_alb = False
            self.include_ecr = False
            self.include_route53 = False
            self.include_cognito = False
            self.include_dynamodb_cache = False
            self.include_scheduler = False
            self.include_ec2_bastion = False
            self.include_s3_frontend = False
            self.include_cloudfront = False
            self.include_frontend = False
            self.include_ssm = False
        elif self.deployment_topology == DeploymentTopology.SERVICE_ON_SHARED_LAYER:
            # Networking, the database cluster, the encryption key and the OIDC
            # provider all come from the shared base layer's remote state —
            # this stack never creates its own.
            if not self.shared_state.bucket:
                raise ValueError(
                    "shared_state.bucket is required when "
                    "deployment_topology=service_on_shared_layer — it is the S3 "
                    "bucket holding the shared base layer's Terraform state."
                )
            if not self.service_db_name:
                raise ValueError(
                    "service_db_name is required when "
                    "deployment_topology=service_on_shared_layer — it is this "
                    "service's logical database/schema name inside the shared "
                    "Aurora cluster."
                )
            self.include_vpc = False
            self.include_rds = False
            self.include_kms = False
            # The service's own DB credentials always live in a Secrets
            # Manager secret (aws_secretsmanager_secret.service_db), so the
            # task definition's secrets block and the execution role's read
            # access to it must be generated too.
            self.include_secrets_manager = True

        if self.events.enabled and not (
            self.deployment_topology == DeploymentTopology.SERVICE_ON_SHARED_LAYER and self.include_ecs
        ):
            raise ValueError(
                "events (publishes/subscribes_to) needs deployment_topology="
                "service_on_shared_layer with include_ecs — the bus comes from the "
                "shared base layer (shared_layer.event_bus_name) and the permissions "
                "go on the ECS task role."
            )

        if self.include_ecs:
            self.include_ecr = True
            self.include_alb = True
        if self.include_frontend:
            self.include_s3_frontend = True
            self.include_cloudfront = True
        if self.include_rds:
            self.include_kms = True
        if self.include_route53:
            self.include_alb = True
        if self.include_scheduler and (self.include_ec2_bastion or self.include_rds):
            pass  # scheduler makes sense with compute resources
        return self

    def get_path_base(self, env: str) -> str:
        return self.path_base_pattern.replace("{project}", self.project_name).replace("{env}", env)

    def to_yaml(self) -> str:
        return yaml.dump(self.model_dump(mode="json"), default_flow_style=False, sort_keys=False)

    @classmethod
    def from_yaml(cls, text: str) -> "ProjectConfig":
        data = yaml.safe_load(text)
        return cls.model_validate(data)
