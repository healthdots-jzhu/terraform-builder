"""Shared EventBridge bus (shared_base_layer) and per-service event wiring
(service_on_shared_layer `events:`), matching libs/messaging's
AwsEventBridge transport in group-member-enrollment."""

import re

import pytest
from pydantic import ValidationError

from terraform_builder.generator import generate_all
from terraform_builder.models import ProjectConfig

SHARED_STATE = {"bucket": "shared-state-bucket"}


def _service(tmp_path, **events):
    generate_all(
        ProjectConfig(
            project_name="billing-service",
            deployment_topology="service_on_shared_layer",
            include_ecs=True,
            shared_state=SHARED_STATE,
            service_db_name="billing",
            events=events,
            output_dir=str(tmp_path),
        )
    )
    return (tmp_path / "terraform" / "ecs.tf").read_text()


def test_shared_layer_creates_and_outputs_the_bus_when_named(tmp_path):
    generate_all(
        ProjectConfig(
            project_name="platform-infrastructure",
            deployment_topology="shared_base_layer",
            shared_layer={"event_bus_name": "healthdots-platform"},
            output_dir=str(tmp_path),
        )
    )
    main = (tmp_path / "terraform" / "main.tf").read_text()
    outputs = (tmp_path / "terraform" / "outputs.tf").read_text()
    assert 'resource "aws_cloudwatch_event_bus" "shared"' in main
    assert 'name = "healthdots-platform"' in main
    assert 'output "event_bus_name"' in outputs and 'output "event_bus_arn"' in outputs


def test_shared_layer_without_a_bus_name_is_unchanged(tmp_path):
    generate_all(
        ProjectConfig(project_name="p", deployment_topology="shared_base_layer", output_dir=str(tmp_path))
    )
    assert "aws_cloudwatch_event_bus" not in (tmp_path / "terraform" / "main.tf").read_text()
    assert "event_bus" not in (tmp_path / "terraform" / "outputs.tf").read_text()


def test_subscriber_gets_queue_dlq_rule_target_and_locked_down_queue_policy(tmp_path):
    ecs = _service(tmp_path, subscribes_to=["platform.carrier.changed.v1"])

    for resource in ("aws_sqs_queue\" \"events\"", "aws_sqs_queue\" \"events_dlq\"", "aws_cloudwatch_event_rule\" \"events\"",
                     "aws_cloudwatch_event_target\" \"events\"", "aws_sqs_queue_policy\" \"events\""):
        assert f'resource "{resource}' in ecs
    assert "maxReceiveCount     = 5" in ecs
    rule = re.search(r'resource "aws_cloudwatch_event_rule" "events" \{.*?\n\}', ecs, re.S).group(0)
    assert '"platform.carrier.changed.v1"' in rule
    assert "event_bus_name = local.event_bus_name" in rule
    # Only this service's own rule may send to its queue.
    assert '"aws:SourceArn" = aws_cloudwatch_event_rule.events.arn' in ecs
    assert '"sqs:ReceiveMessage"' in ecs and "events:PutEvents" not in ecs


def test_container_gets_the_messaging_settings_libs_messaging_reads(tmp_path):
    ecs = _service(tmp_path, subscribes_to=["platform.carrier.changed.v1"])
    assert '{ name = "Messaging__Transport", value = "AwsEventBridge" }' in ecs
    assert '{ name = "Messaging__Aws__EventBusName", value = local.event_bus_name }' in ecs
    # The queue name the app is told is the queue Terraform creates.
    assert '{ name = "Messaging__Aws__QueueName", value = aws_sqs_queue.events.name }' in ecs


def test_publisher_only_gets_putevents_and_no_queue(tmp_path):
    ecs = _service(tmp_path, publishes=True)
    assert '"events:PutEvents"' in ecs
    assert "aws_sqs_queue" not in ecs
    assert "Messaging__Aws__QueueName" not in ecs


def test_no_events_means_no_event_resources_or_settings(tmp_path):
    ecs = _service(tmp_path)
    assert "event_bus" not in ecs and "Messaging__" not in ecs


@pytest.mark.parametrize("bad", ["carrierChanged", "platform.carrier.changed", "Platform.Carrier.Changed.v1"])
def test_event_types_must_be_versioned_lowercase_names(bad):
    with pytest.raises(ValidationError):
        ProjectConfig(
            project_name="p", deployment_topology="service_on_shared_layer", include_ecs=True,
            shared_state=SHARED_STATE, service_db_name="p", events={"subscribes_to": [bad]},
        )


def test_events_are_rejected_outside_a_shared_layer_service():
    with pytest.raises(ValidationError):
        ProjectConfig(project_name="p", include_ecs=True, events={"publishes": True})
