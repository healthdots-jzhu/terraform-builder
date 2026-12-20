# CLAUDE.md

## Purpose
Interactive Python CLI wizard that generates production-ready Terraform scripts and GitHub Actions workflows for AWS infrastructure. Modeled after the HealthDots Portfolio platform architecture.

## Project Structure
- `terraform_builder/cli.py`: Click CLI — `init`, `generate`, `list-services` commands.
- `terraform_builder/models/__init__.py`: Pydantic v2 configuration models with 15 AWS service toggles and automatic dependency resolution.
- `terraform_builder/wizard/runner.py`: InquirerPy interactive prompt flow (7 sections).
- `terraform_builder/wizard/validators.py`: CIDR, project name, and port validators.
- `terraform_builder/generator/base.py`: Jinja2 environment setup, `render_template()`, `write_rendered()`.
- `terraform_builder/generator/escaping.py`: `escape_for_backstage()`, applied by `render_template()` when `output_escaping: backstage`.
- `terraform_builder/generator/engine.py`: `generate_all()` orchestrator.
- `terraform_builder/generator/terraform_gen.py`: Renders 16 Terraform templates.
- `terraform_builder/generator/workflow_gen.py`: Renders 7 GitHub Actions workflow templates.
- `terraform_builder/generator/dockerfile_gen.py`: Renders framework-specific Dockerfiles (dotnet, nodejs, python, go).
- `terraform_builder/generator/misc_gen.py`: Renders scaffolding (.gitignore, README, docker-compose, .env.example).
- `terraform_builder/templates/`: 31 Jinja2 templates organized in `terraform/`, `workflows/`, `dockerfiles/`, `misc/`.
- `tests/`: pytest suite covering models, validators, template rendering, generated-YAML validity, workflow/Terraform name agreement, Backstage escaping, and integration.
- `docs/`: Template authoring guide, deployment walkthrough, configuration reference.

## Tech Stack
- Python 3.10+, Click, InquirerPy, Jinja2 (StrictUndefined), Pydantic v2, PyYAML, Rich
- Testing: pytest + pytest-cov
- Build: setuptools via pyproject.toml

## Local Development (PowerShell)

```powershell
# Install
Set-Location terraform-builder
pip install -e ".[dev]"

# Run tests
python -m pytest tests/ -v

# Interactive wizard
terraform-builder init

# Regenerate from config
terraform-builder generate -c terraform-builder.yaml
```

## Key Conventions
- Templates receive `config` (ProjectConfig instance) as sole Jinja2 context variable.
- Conditional blocks: `{% if config.include_xxx %}`.
- Workflow templates: `${{ }}` must be wrapped in `{% raw %}...{% endraw %}`.
- Template attribute names must match Pydantic model field names exactly.
- Generators import from `generator.base`, never from `generator.engine` (circular import prevention).
- `ProjectConfig.resolve_dependencies()` auto-enables: ECS→ECR+ALB, Frontend→S3+CloudFront, RDS→KMS.

## Generated Output
- `terraform/` — HCL files with sub-modules (bootstrap_orchestration, ci_aws_oidc, github_provider)
- `.github/workflows/` — Numbered CI/CD workflows (0.1, 0.2, 1-5)
- `{backend_app_path}/Dockerfile` — Framework-specific containerization
- Root scaffolding: .gitignore, .env.example, README.md, docker-compose.yml

## AWS Services (15 toggleable)
VPC (always on), RDS PostgreSQL, ECS Fargate, ALB, ECR, Route53, KMS, Secrets Manager, SSM Parameter Store, Cognito, DynamoDB Cache, Lambda Scheduler, EC2 Bastion, S3 Frontend, CloudFront.

## Deployment Topologies (`deployment_topology`, default `standalone`)
- `standalone`: unchanged pre-existing behavior — own VPC, own RDS instance, own KMS key.
- `shared_base_layer`: generates the account-wide shared stack instead of a per-service stack — VPC, Aurora **cluster** (`AuroraConfig`, not `RdsConfig`), shared S3 bucket, KMS key, and the real GitHub OIDC provider (one per account — applied once, by a human). Every per-service toggle (ECS/ALB/Route53/...) is forced off in `resolve_dependencies()`.
- `service_on_shared_layer`: per-service project that reads the shared layer's outputs via `data.terraform_remote_state.shared` instead of creating its own VPC/Aurora/KMS/OIDC provider (`include_vpc`/`include_rds`/`include_kms` forced off). Requires `shared_state.bucket` and `service_db_name` — `resolve_dependencies()` raises `ValueError` if either is missing. Still creates its own ECS/ALB/IAM role/log group, plus a `service_db` Secrets Manager entry and an `aws_security_group_rule` tightening the shared Aurora SG to this service's own ECS tasks.
- Set via YAML config + `generate -c`, not yet wired into the interactive wizard (`wizard/runner.py`) — a reasonable next step, not done here to keep this change scoped.
- `service_on_shared_layer` creates its database role and database through a one-off ECS task (`aws_ecs_task_definition.db_bootstrap`, psql with the shared master secret, idempotent), started by workflow `1.1-bootstrap-service-db` via `ecs:RunTask` — GitHub-hosted runners have no network path to the cluster themselves. Role and database names are per environment (`<service_db_name>_<env>`), since every environment shares the one cluster. The bootstrap SQL was tested against Postgres 16 with a non-superuser CREATEROLE/CREATEDB master; change it only with a re-test.
- Events: `shared_layer.event_bus_name` (shared_base_layer) creates the account's EventBridge bus and outputs `event_bus_name`/`event_bus_arn`. A service_on_shared_layer service declares `events: {publishes, subscribes_to: [<cloudevents types>]}`: publishing grants `events:PutEvents` on the bus; subscribing generates its own SQS queue + DLQ (maxReceiveCount 5), an EventBridge rule on the shared bus matching those `detail-type`s, a queue policy limited to that rule, and receive permissions. Either way the container gets the `Messaging__*` settings group-member-enrollment's `libs/messaging` AwsEventBridge transport reads. Tests: `test_events_terraform.py`.
- `ci_aws_oidc/main.tf.j2`'s `existing_oidc_provider_arn` is now optional on every topology — empty falls back to `data "aws_iam_openid_connect_provider"` looked up by URL.
- Real consumers of the generated output, if tracing where it ends up: `healthdots-jzhu/platform-infrastructure` (shared_base_layer, committed as-is) and `healthdots-jzhu/group-member-enrollment`'s `backstage-templates/dotnet-service/skeleton/` (service_on_shared_layer with `output_escaping: backstage` and Backstage tokens as the per-service values; see "Backstage skeletons" below).
- When touching `main.tf.j2`/`ecs.tf.j2`: topology-conditional resources rely on three `locals` blocks defining `vpc_id`/`public_subnet_ids`/`private_subnet_ids`, `kms_key_arn`, and (service_on_shared_layer only) the `aurora_*`/`oidc_provider_arn`/`shared_bucket_name` locals — exactly one branch per topology defines each one, so downstream code can reference `local.*` uniformly regardless of topology. Don't reintroduce a direct `aws_vpc.main.id`/`aws_subnet.*.id`/`aws_kms_key.main.arn` reference outside the block that creates that resource.

## Backstage skeletons (`output_escaping: backstage`)
- Backstage's `fetch:template` evaluates **every** `${{ }}` in a skeleton file, not just nested ones — so generated workflows need every GitHub Actions expression raw-wrapped. `escape_for_backstage()` does that after rendering; Backstage `values.*` tokens stay live, including inside a GHA expression.
- Verify Backstage-facing changes by rendering, not by reasoning: `test_backstage_escaping.py` renders the escaped output with Backstage-style delimiters and requires byte-identical results to a literal-values generation. Don't replace that with a string-replace of the tokens — that check passed while the skeleton couldn't scaffold at all.
- `ecs.container_port` accepts a Backstage token; emit numeric fields bare in templates (never quote them to "help" a token — inside `jsonencode` a quoted number stays a string).
- Workflow and Terraform must agree on resource names (ECR repo, ECS cluster/service); `test_workflow_terraform_naming.py` evaluates both sides. Derive names in workflows from `vars.PROJECT_NAME`, not by splicing `config.project_name` into a GHA expression.

## High-Risk Areas
- Circular imports: `generator.engine` ↔ generator modules — use `generator.base` for shared code.
- Template attribute mismatches: `StrictUndefined` catches at render time.
- Jinja2/GitHub Actions expression collision: missing `{% raw %}` causes empty values.
- Jinja2 whitespace control (`trim_blocks=True`/`lstrip_blocks=True` in `generator/base.py`) silently eats the newline right after a block tag and the indentation right before one. A `{% raw %}...{% endraw %}` span ending a YAML line will merge that line into the next one (e.g. `env:` landing on the same line as the value above it) unless a blank buffer line follows it in the `.j2` source; a `{% raw %}` tag starting an indented line will lose that indentation unless written as `{%+ raw %}`. This bit several of the workflow templates (fixed; see `test_workflow_yaml_validity.py`) and is easy to reintroduce when adding a new `{% raw %}` span — after editing any workflow `.j2`, regenerate and `yaml.safe_load` the result, don't just eyeball the template source.
- Dependency resolution runs in `model_validator(mode="after")` — YAML reflects resolved state.

## Agent Guardrails
- Keep changes scoped; avoid broad refactors unless requested.
- When modifying templates, verify attribute names match model field names.
- When changing models, search all templates for impacted references.
- After any change, run `python -m pytest tests/ -v` to validate.
- Use PowerShell command style in documentation.
