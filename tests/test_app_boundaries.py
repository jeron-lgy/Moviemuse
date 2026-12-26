"""Keep controller and worker services independent of the HTTP entry point."""

import ast
import unittest
from importlib.util import resolve_name
from pathlib import Path


class AppBoundaryTest(unittest.TestCase):
    def test_service_imports(self):
        root = Path(__file__).resolve().parents[1]
        for group in ("controller", "worker", "shared"):
            folder = root / "app" / group
            self.assertTrue((folder / "__init__.py").is_file())
            for path in folder.rglob("*.py"):
                package = ".".join(path.parent.relative_to(root).parts)
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        module = resolve_name("." * node.level + (node.module or ""), package)
                        names = [f"{module}.{alias.name}" for alias in node.names]
                    else:
                        continue
                    for name in names:
                        if name.startswith("app."):
                            self.assertIn(
                                name.split(".")[1], {group, "shared"},
                                f"{path.name}:{node.lineno} imports {name}",
                            )
