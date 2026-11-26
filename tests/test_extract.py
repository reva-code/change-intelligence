from changeintel.java_extract import extract_java
from changeintel.project_extract import extract_config, extract_pom, extract_readme


def test_receiver_types_resolve_through_fields_params_and_statics():
    src = b"""
    package a;
    class S {
      private final Repo repo;
      void run(Dto d) { Thing t = new Thing(); repo.save(d); d.getName(); t.go(); Util.help(); helper(); }
      void helper() {}
    }"""
    m = extract_java(src)["classes"][0]["methods"][0]
    got = {(c["receiver_kind"], c["receiver_type"], c["name"]) for c in m["calls"]}
    assert ("var", "Repo", "save") in got
    assert ("var", "Dto", "getName") in got
    assert ("var", "Thing", "go") in got
    assert ("static", "Util", "help") in got
    assert ("self", None, "helper") in got


def test_string_constants_fold_into_request_paths_and_config_keys():
    src = b"""
    package a;
    class T {
      private static final String BASE = "/api/v4";
      @Value("${svc.url}") private String url;
      void a() { mvc.perform(patch(BASE + "/product/" + id)); rest.postForObject(url + "/msg", body, Object.class); }
    }"""
    c = extract_java(src)["classes"][0]
    m = c["methods"][0]
    assert m["http_requests"] == [{"method": "PATCH", "path": "/api/v4/product/{*}", "line": 6}]
    assert "${svc.url}/msg" in [s["value"] for s in m["strings"]]
    assert c["value_keys"] == ["${svc.url}"]


def test_pom_lists_commented_out_modules():
    pom = extract_pom(b"<project><artifactId>r</artifactId><modules><module>a</module><!-- <module>b</module> --></modules></project>")
    assert pom["modules"] == ["a"] and pom["commented_modules"] == ["b"]


def test_config_urls_use_placeholder_defaults():
    cfg = extract_config(b"x:\n  url: ${X_URL:http://localhost:8081/api}\n", "application.yml")
    assert cfg["urls"][0]["port"] == 8081 and cfg["urls"][0]["path"] == "/api"


def test_readme_tables():
    r = extract_readme(b"# T\n| Service | Team |\n|--|--|\n| a | Atlas |\n")
    assert r["tables"][0]["rows"] == [{"Service": "a", "Team": "Atlas"}]


def test_workflow_java_version():
    from changeintel.project_extract import extract_workflow
    w = extract_workflow(b"name: CI\non: [push]\njobs:\n  b:\n    steps:\n      - uses: actions/setup-java@v4\n        with:\n          java-version: '17'\n      - run: mvn -B package\n")
    assert w["java_versions"] == ["17"] and w["runs_tests"] is False


def test_ci_status_is_cached_and_tolerates_errors(tmp_path):
    from changeintel.ci_status import ci_status, ci_summary
    from changeintel.store import Store
    st = Store(tmp_path / "x.db")
    calls = []
    def fetch(slug, sha):
        calls.append(sha)
        return {"state": "failure", "source": "commit", "errors": ["boom"], "runs": [], "commit": sha}
    assert ci_status(st, "o/r", "abc", fetch)["state"] == "failure"
    assert ci_status(st, "o/r", "abc", fetch)["errors"] == ["boom"] and calls == ["abc"]
    def broken(slug, sha):
        raise RuntimeError("no network")
    assert ci_status(st, "o/r", "def", broken)["state"] == "unknown"
    assert ci_summary({"state": "failure", "source": "commit", "errors": ["boom"]}).endswith("boom")
