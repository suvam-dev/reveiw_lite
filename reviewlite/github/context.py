import ast
import re
from collections.abc import Callable
from pathlib import PurePosixPath

from reviewlite.agent.schemas import LookupRequest

_SYMBOL = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


class ContextLookups:
    def __init__(
        self,
        read_file: Callable[[str], str | None],
        list_tree: Callable[[], dict],
        previous_reviews: Callable[[], list[dict]],
        patches: dict[str, str],
    ):
        self.read_file = read_file
        self.list_tree = list_tree
        self.previous_reviews = previous_reviews
        self.patches = patches

    def __call__(self, request: LookupRequest):
        tool, path, symbol = request.tool, request.path, request.symbol
        if tool == "get_pr_diff":
            return self.patches.get(path)
        if tool == "get_file_tree":
            data = self.list_tree()
            return {
                "paths": [
                    item for item in data.get("paths", []) if item.startswith(path)
                ][:100],
                "truncated": data.get("truncated", False),
            }
        if tool == "get_previous_reviews":
            return [
                review
                for review in self.previous_reviews()
                if not path or review["path"] == path
            ][:10]
        if tool == "get_tests":
            name = PurePosixPath(path).stem
            return [
                item
                for item in self.list_tree().get("paths", [])
                if PurePosixPath(item).stem
                in {f"test_{name}", f"{name}_test", f"{name}.test", f"{name}.spec"}
            ][:10]
        text = self.read_file(path)
        if text is None:
            return None
        if tool == "search_code" and _SYMBOL.fullmatch(symbol):
            matches = (
                {"line": index, "text": line[:320]}
                for index, line in enumerate(text.splitlines(), 1)
                if symbol in line
            )
            result = []
            for match in matches:
                result.append(match)
                if len(result) == 10:
                    break
            return result
        if tool not in {"get_dependencies", "static_analysis"} or not path.endswith(
            ".py"
        ):
            return None
        try:
            tree = ast.parse(text)
        except (SyntaxError, RecursionError):
            return {"parseable_python": False}
        if tool == "static_analysis":
            return {
                "parseable_python": True,
                "definitions": [
                    {
                        "name": node.name,
                        "line": node.lineno,
                        "end_line": node.end_lineno,
                    }
                    for node in tree.body
                    if isinstance(
                        node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                    )
                ][:40],
            }
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = "." * node.level + (node.module or "")
                imports.append(module)
            if len(imports) >= 40:
                break
        return imports[:40]
