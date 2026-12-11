import re
import sys
from pathlib import Path

import pytest

# The script ships as a code block in the skill's reference file; the tests import that block.
REFERENCE = Path(__file__).parents[2] / "plugin/skills/knowledge-base/references/sync.md"


def pytest_configure(config):
    source = re.search(r"````python\n(.*?)\n````", REFERENCE.read_text(), re.S).group(1)
    target = Path(config.rootpath) / ".pytest_cache" / "kb_sync_module"
    target.mkdir(parents=True, exist_ok=True)
    (target / "kb_sync.py").write_text(source + "\n")
    sys.path.insert(0, str(target))


@pytest.fixture
def platform(monkeypatch, tmp_path):
    from fake_platform import FakePlatform

    fake = FakePlatform().start()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PLATFORM_GRAPHQL_URL", fake.url)
    monkeypatch.setenv("PLATFORM_AGENT_TOKEN", fake.token)
    for name in ("PLATFORM_KNOWLEDGE_TOKEN", "PLATFORM_SESSION_ID", "PLATFORM_PROFILE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    yield fake
    fake.stop()


@pytest.fixture
def mirror(tmp_path):
    directory = tmp_path / "mirror"
    directory.mkdir()
    return directory
