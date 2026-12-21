"""The OpenAPI schema documents the step 5 endpoints: JWT security, methods and exact shapes."""

import pytest
from drf_spectacular.generators import SchemaGenerator

ME = "/api/v1/auth/me/"
WORKSPACES = "/api/v1/auth/me/workspaces/"
COMPANY_ME = "/api/v1/companies/{company_id}/me/"


@pytest.fixture(scope="module")
def schema():
    return SchemaGenerator().get_schema(request=None, public=True)


def component(schema, operation, status="200"):
    ref = operation["responses"][status]["content"]["application/json"]["schema"]["$ref"]
    return schema["components"]["schemas"][ref.rsplit("/", 1)[1]]


def test_every_operation_needs_a_jwt_and_nothing_else_is_routed(schema):
    paths = schema["paths"]
    assert set(paths[ME]) == {"get", "patch"} and set(paths[WORKSPACES]) == {"get", "post"}  # post: step 6
    assert set(paths[COMPANY_ME]) == {"get"}
    for path, method in ((ME, "get"), (ME, "patch"), (WORKSPACES, "get"), (WORKSPACES, "post"), (COMPANY_ME, "get")):
        assert paths[path][method]["security"] == [{"jwtAuth": []}], (path, method)


def test_the_documented_shapes(schema):
    paths = schema["paths"]
    me = component(schema, paths[ME]["get"])
    assert set(me["properties"]) == {
        "id", "email", "first_name", "last_name", "full_name", "phone", "email_verified", "created_at", "last_login",
    }
    assert component(schema, paths[ME]["patch"]) == me
    body = paths[ME]["patch"]["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]
    assert set(schema["components"]["schemas"][body]["properties"]) == {"first_name", "last_name", "phone"}
    page = component(schema, paths[WORKSPACES]["get"])
    assert set(page["properties"]) >= {"count", "next", "previous", "results"}
    item = schema["components"]["schemas"][page["properties"]["results"]["items"]["$ref"].rsplit("/", 1)[1]]
    assert set(item["properties"]) == {"id", "name", "slug", "status", "timezone", "membership"}
    context = component(schema, paths[COMPANY_ME]["get"])
    assert set(context["properties"]) == {"company", "membership", "permissions"}
    assert context["properties"]["permissions"]["type"] == "object"
