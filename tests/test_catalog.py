from types import SimpleNamespace

from changeintel.catalog import entities, repo_resource
from changeintel.store import Edge, Graph, Node

REPO = SimpleNamespace(name="subscription-engine", slug="reva-code/subscription-engine",
                       url="https://github.com/reva-code/subscription-engine", branch="main")


def graph() -> Graph:
    g = Graph()
    g.add_node(Node("repo:subscription-engine", "repository", "subscription-engine", attrs={"description": "Engine"}))
    g.add_node(Node("module:inventory", "module", "inventory",
                    attrs={"status": "built", "is_service": True, "team": "Nova", "tmf_api": "TMF637", "endpoints": 1}))
    g.add_node(Node("module:usage", "module", "usage", attrs={"status": "built", "is_service": True, "team": "Nova"}))
    g.add_node(Node("endpoint:inventory:get", "endpoint", "GET /product", module="inventory"))
    g.add_edge(Edge("module:usage", "module:inventory", "CALLS_SERVICE", "config", 0.9))
    return g


def test_every_component_depends_on_the_repository_resource():
    comps = {e["metadata"]["name"]: e for e in entities(graph(), REPO) if e["kind"] == "Component"}
    assert repo_resource(REPO) == "resource:default/subscription-engine-repo"
    assert comps["inventory"]["spec"]["dependsOn"] == ["resource:default/subscription-engine-repo"]
    assert comps["usage"]["spec"]["dependsOn"] == ["resource:default/subscription-engine-repo", "component:inventory"]


def test_repository_resource_is_not_generated():
    # it lives in the repository's own catalog-info.yaml, so people with repo access can edit it
    assert not [e for e in entities(graph(), REPO) if e["kind"] == "Resource"]
