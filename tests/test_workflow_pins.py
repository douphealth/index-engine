# -*- coding: utf-8 -*-
"""Every third-party action in the workflows is pinned to a full commit SHA: a moved tag cannot change what runs with
the hosted runner's secrets (WordPress credentials, the backup key, the dashboard token)."""
import pathlib
import re
import unittest

WORKFLOWS = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"
USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)", re.M)


class WorkflowPins(unittest.TestCase):
    def test_every_action_is_pinned_to_a_commit(self):
        files = sorted(WORKFLOWS.glob("*.yml"))
        self.assertTrue(files, "no workflows found")
        loose = []
        for f in files:
            for ref in USES.findall(f.read_text(encoding="utf-8")):
                if ref.startswith("./"):
                    continue                    # a workflow of this repository, versioned with it
                if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref):
                    loose.append(f"{f.name}: {ref}")
        self.assertEqual(loose, [], "actions not pinned to a 40-character commit SHA")


if __name__ == "__main__":
    unittest.main()
