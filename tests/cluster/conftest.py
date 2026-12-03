import re
import sys
from pathlib import Path

# The script ships as a code block in the skill's reference file; the tests import that block.
REFERENCE = Path(__file__).parents[2] / "plugin/skills/implementing-decision-boxes/references/cluster.md"


def pytest_configure(config):
    source = re.search(r"````python\n(.*?)\n````", REFERENCE.read_text(), re.S).group(1)
    target = Path(config.rootpath) / ".pytest_cache" / "cluster_module"
    target.mkdir(parents=True, exist_ok=True)
    (target / "cluster.py").write_text(source + "\n")
    sys.path.insert(0, str(target))
