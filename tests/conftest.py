"""A tiny two-service Spring repository used by the engine tests."""
from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest

FILES = {
    "README.md": """
        # Mini Engine
        | Service | TMF API | Team |
        |---------|---------|------|
        | inventory | TMF637 | Nova |
        | usage | TMF677 | Nova |
    """,
    "pom.xml": """
        <project><modelVersion>4.0.0</modelVersion><groupId>x</groupId><artifactId>mini</artifactId>
        <packaging>pom</packaging><description>Mini engine</description>
        <properties><skipTests>true</skipTests></properties>
        <modules><module>inventory</module><module>usage</module><!-- <module>legacy</module> --></modules></project>
    """,
    "inventory/pom.xml": "<project><artifactId>inventory</artifactId></project>",
    "inventory/src/main/resources/application.yml": "server:\n  port: 8084\n",
    "inventory/src/main/java/x/inv/InventoryApp.java": """
        package x.inv;
        @SpringBootApplication
        public class InventoryApp {}
    """,
    "inventory/src/main/java/x/inv/Status.java": """
        package x.inv;
        public enum Status { active, suspended, terminated }
    """,
    "inventory/src/main/java/x/inv/Product.java": """
        package x.inv;
        @Entity
        @Table(name = "product")
        public class Product { private String id; private Status status; }
    """,
    "inventory/src/main/java/x/inv/ProductRepository.java": """
        package x.inv;
        public interface ProductRepository extends JpaRepository<Product, String> {}
    """,
    "inventory/src/main/java/x/inv/StatusMachine.java": """
        package x.inv;
        public final class StatusMachine {
            public static void validate(Status from, Status to) { if (from == to) { throw new IllegalStateException(); } }
        }
    """,
    "inventory/src/main/java/x/inv/ProductService.java": """
        package x.inv;
        @Service
        @RequiredArgsConstructor
        public class ProductService {
            private final ProductRepository repo;
            public static final String EVENT_STATE = "ProductStateChangeEvent";
            public Product get(String id) { return repo.findById(id).orElseThrow(); }
            public Product patch(String id, Status s) {
                Product p = get(id);
                StatusMachine.validate(p.getStatus(), s);
                publish(EVENT_STATE);
                return repo.save(p);
            }
            private void publish(String type) {}
            public void untestedHelper(String id) { if (id == null) { return; } get(id); }
        }
    """,
    "inventory/src/main/java/x/inv/ProductController.java": """
        package x.inv;
        @RestController
        @RequestMapping("/api/v4")
        @RequiredArgsConstructor
        public class ProductController {
            private final ProductService service;
            @GetMapping("/product/{id}")
            public Product get(@PathVariable String id) { return service.get(id); }
            @PatchMapping("/product/{id}")
            public Product patch(@PathVariable String id, @RequestBody Status s) { return service.patch(id, s); }
        }
    """,
    "inventory/src/test/java/x/inv/ProductServiceTest.java": """
        package x.inv;
        @ExtendWith(MockitoExtension.class)
        class ProductServiceTest {
            @Mock ProductRepository repo;
            @InjectMocks ProductService service;
            @Test void patch_rejectsSameStatus() { when(repo.findById("1")).thenReturn(null); service.patch("1", Status.active); }
        }
    """,
    "inventory/src/test/java/x/inv/ProductControllerTest.java": """
        package x.inv;
        @WebMvcTest(ProductController.class)
        class ProductControllerTest {
            private static final String BASE = "/api/v4";
            @MockBean ProductService service;
            @Test void get_returns200() throws Exception { mvc.perform(get(BASE + "/product/" + "p1")); }
        }
    """,
    "usage/pom.xml": "<project><artifactId>usage</artifactId></project>",
    "usage/src/main/resources/application.yml": "server:\n  port: 8091\nclients:\n  inventory:\n    base-url: http://localhost:8084/api/v4\n",
    "usage/src/main/java/x/use/UsageApp.java": """
        package x.use;
        @SpringBootApplication
        public class UsageApp {}
    """,
    "usage/src/main/java/x/use/InventoryClient.java": """
        package x.use;
        @Component
        public class InventoryClient {
            private final WebClient web;
            public InventoryClient(WebClient.Builder b, @Value("${clients.inventory.base-url}") String baseUrl) {
                this.web = b.baseUrl(baseUrl).build();
            }
            public boolean isActive(String id) { return web.get().uri("/product/{id}", id).retrieve() != null; }
        }
    """,
    "usage/src/main/java/x/use/UsageService.java": """
        package x.use;
        @Service
        @RequiredArgsConstructor
        public class UsageService {
            private final InventoryClient inventory;
            public void record(String productId) { if (!inventory.isActive(productId)) { throw new IllegalStateException(); } }
        }
    """,
    ".github/workflows/ci.yml": "name: CI\non: [push]\njobs:\n  build:\n    steps:\n      - run: mvn -B package\n",
}


def write_repo(root: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        f = root / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(textwrap.dedent(text).lstrip("\n"))


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def mini_repo(tmp_path: Path):
    """A committed git repo plus a GitHubRepo pointing at it (no network)."""
    from changeintel.github import GitHubRepo

    work = tmp_path / "repos"
    root = work / "mini-engine"
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    write_repo(root, FILES)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "initial")
    repo = GitHubRepo("https://github.com/example/mini-engine", work)
    return repo


@pytest.fixture()
def indexed(tmp_path, mini_repo):
    from changeintel.indexer import Indexer
    from changeintel.store import Store

    store = Store(tmp_path / "ci.db")
    ix = Indexer(store, mini_repo)
    snap = ix.index()
    return store, ix, mini_repo, snap


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch, tmp_path_factory):
    """Tests must never call the real claude CLI (it spends the user's subscription), never send anything to
    Langfuse and never read the real SDK transcripts."""
    monkeypatch.setenv("CI_LANGFUSE", "off")
    monkeypatch.setenv("CI_SEMANTIC", "off")          # no background index build (or model download) in tests
    monkeypatch.delenv("CI_BACKSTAGE_TOKEN", raising=False)     # ...and never the real Backstage token
    monkeypatch.setenv("CI_BACKSTAGE_ENV_FILE", str(tmp_path_factory.mktemp("secrets") / "none.env"))
    monkeypatch.setenv("CI_TRANSCRIPTS_DIR", str(tmp_path_factory.mktemp("transcripts")))
    import subprocess as sp
    real = sp.run

    def guarded(cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("claude"):
            raise AssertionError("test tried to call the real claude CLI")
        return real(cmd, *a, **kw)
    monkeypatch.setattr(sp, "run", guarded)
    from changeintel.agentic import runner as agent_runner

    def no_sdk(self, spec):
        raise AssertionError("test tried to start a real Claude Agent SDK session")
    monkeypatch.setattr(agent_runner.SdkRunner, "run", no_sdk)
    # ...and never reach the real LiteLLM proxy: the gateway is off unless a test installs a fake one
    monkeypatch.setenv("CI_LLM_GATEWAY", "off")
    from changeintel import llm_gateway
    monkeypatch.setattr(llm_gateway, "_current", None)
