"""output_escaping: backstage — generated files must survive Backstage's renderer.

The strongest check is an equivalence one: generate a project once with
literal names, and once with Backstage scaffolder tokens in their place plus
``output_escaping=backstage``; then render the second output the way
Backstage's ``fetch:template`` does (``${{``/``}}`` variable delimiters,
default ``{% %}``/``{# #}`` tags, no whitespace trimming) and require it to be
byte-for-byte identical to the first, paths included. Jinja2 is used as the
stand-in renderer here; for this subset (variables, raw blocks, comments)
its lexing matches Nunjucks.
"""

import pathlib

import jinja2
import pytest

from terraform_builder.generator import generate_all
from terraform_builder.generator.escaping import (
    BackstageEscapingError,
    escape_for_backstage,
)
from terraform_builder.models import ProjectConfig

VALUES = {"name": "billing-service", "namespace": "BillingService", "databaseName": "billing", "port": 5104}

_backstage_like = jinja2.Environment(
    variable_start_string="${{",
    variable_end_string="}}",
    keep_trailing_newline=True,
    undefined=jinja2.StrictUndefined,  # an un-escaped GHA expression fails loudly
)


def _render(text: str) -> str:
    return _backstage_like.from_string(text).render(values=VALUES)


def _tree(root: pathlib.Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): p.read_text()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


CASES = {
    "standalone-ecs-frontend": dict(include_ecs=True, include_frontend=True),
    "shared-base-layer": dict(deployment_topology="shared_base_layer"),
    "service-on-shared-layer": dict(
        deployment_topology="service_on_shared_layer",
        include_ecs=True,
        shared_state={"bucket": "shared-state-bucket"},
        service_db_name="__DB__",
        events={"publishes": True, "subscribes_to": ["platform.carrier.changed.v1"]},
    ),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_rendered_backstage_output_equals_literal_output(case, tmp_path):
    kwargs = dict(CASES[case])
    literal_kwargs = {k: (VALUES["databaseName"] if v == "__DB__" else v) for k, v in kwargs.items()}
    token_kwargs = {k: ("${{ values.databaseName }}" if v == "__DB__" else v) for k, v in kwargs.items()}

    literal_dir = tmp_path / "literal"
    generate_all(
        ProjectConfig(
            project_name=VALUES["name"],
            backend_framework="dotnet",
            backend_app_path=f"src/{VALUES['namespace']}.Api",
            ecs={"container_port": VALUES["port"]},
            output_dir=str(literal_dir),
            **literal_kwargs,
        )
    )

    token_dir = tmp_path / "tokens"
    generate_all(
        ProjectConfig(
            project_name="${{ values.name }}",
            backend_framework="dotnet",
            backend_app_path="src/${{ values.namespace }}.Api",
            ecs={"container_port": "${{ values.port }}"},
            output_dir=str(token_dir),
            output_escaping="backstage",
            **token_kwargs,
        )
    )

    expected = _tree(literal_dir)
    actual = {_render(path): _render(text) for path, text in _tree(token_dir).items()}

    assert sorted(actual) == sorted(expected)
    mismatched = [p for p in expected if actual[p] != expected[p]]
    assert not mismatched, f"differs after Backstage-style rendering: {mismatched}"


def test_plain_output_is_unchanged_by_default(tmp_path):
    # NONE (the default) must not touch output: a GHA expression stays bare.
    out = tmp_path / "plain"
    generate_all(ProjectConfig(project_name="demo", include_ecs=True, output_dir=str(out)))
    text = (out / ".github/workflows/2-backend-build-and-push.yml").read_text()
    assert "{% raw %}" not in text
    assert "${{ github.sha }}" in text


class TestEscapeForBackstage:
    def test_gha_expression_wrapped(self):
        assert escape_for_backstage("x: ${{ github.sha }}\n") == "x: {% raw %}${{ github.sha }}{% endraw %}\n"

    def test_backstage_token_left_live(self):
        assert escape_for_backstage("name: ${{ values.name }}") == "name: ${{ values.name }}"

    def test_token_inside_gha_expression_is_spliced_out(self):
        src = "${{ format('{0}-x', '${{ values.name }}') }}"
        escaped = escape_for_backstage(src)
        assert _render(escaped) == "${{ format('{0}-x', 'billing-service') }}"

    def test_braces_inside_quoted_string_do_not_end_expression(self):
        src = "${{ format('}}{0}', github.sha) }}"
        assert _render(escape_for_backstage(src)) == src

    def test_stray_block_and_comment_openers_made_literal(self):
        src = 'echo "${#ARR[@]}" {% not a tag'
        assert _render(escape_for_backstage(src)) == src

    def test_file_without_nunjucks_syntax_untouched(self):
        src = 'resource "x" "y" { name = "${var.project_name}-app" }\n'
        assert escape_for_backstage(src) == src

    def test_unterminated_expression_raises(self):
        with pytest.raises(BackstageEscapingError):
            escape_for_backstage("${{ github.sha ")


def test_container_port_rejects_non_token_strings():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ProjectConfig(project_name="demo", ecs={"container_port": "eighty"})
    assert ProjectConfig(project_name="demo", ecs={"container_port": "8080"}).ecs.container_port == 8080
