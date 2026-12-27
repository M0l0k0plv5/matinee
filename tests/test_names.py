"""Every name the backend's code uses is there: one missing (an import forgotten) shows only when its line runs."""
import builtins
import dis
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALWAYS = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__", "__spec__", "__path__",
                               "__conditional_annotations__"}


def codes(code):
    yield code
    for const in code.co_consts:
        if hasattr(const, "co_code"):
            yield from codes(const)


def missing(source, name="<code>"):
    """The global names used that nothing in the file makes, as (name, line)."""
    top = compile(source, name, "exec")
    made, used = set(ALWAYS), []
    for code in codes(top):
        # (a class's own names are looked up by name too: what it makes counts as made)
        line = code.co_firstlineno
        for op in dis.get_instructions(code):
            line = getattr(op, "line_number", None) or line
            if op.opname in ("STORE_NAME", "STORE_GLOBAL"):
                made.add(op.argval)
            elif op.opname in ("LOAD_GLOBAL", "LOAD_NAME"):
                used.append((op.argval, line))
    return sorted({(n, at) for n, at in used if n not in made})


class NamesTest(unittest.TestCase):
    def test_every_name_used_is_there(self):
        files = sorted((ROOT / "backend").glob("**/*.py"))
        self.assertGreater(len(files), 10)
        found = [f"{f.relative_to(ROOT)}:{at} {n}" for f in files for n, at in missing(f.read_text(), str(f))]
        self.assertEqual(found, [])

    def test_a_missing_one_is_found(self):
        self.assertEqual(missing("import os\ndef f(a):\n    return os.path, a, gone(len(a))\n"), [("gone", 3)])


if __name__ == "__main__":
    unittest.main()
