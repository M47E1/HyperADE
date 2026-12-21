import unittest
from unittest.mock import Mock

from hyperade_node_agent import NodeApp


class WorkspaceNames(unittest.TestCase):
    def test_shortest_distinguishing_parent_without_mutating_adapter(self):
        rows = [{"id": "a", "name": "scratch", "path": "/work/a/shared/scratch"},
                {"id": "b", "name": "Scratch", "path": "/work/b/shared/Scratch"},
                {"id": "c", "name": "scratch", "path": r"C:\work\scratch"},
                {"id": "/work/project", "name": "Custom title"}]
        app = Mock()
        app._adapter.return_value.list_workspaces.return_value = rows
        result = NodeApp.list_workspaces(app, "codex")
        self.assertEqual([r["name"] for r in result], ["scratch · a/shared", "Scratch · b/shared",
                                                       "scratch · work", "Custom title"])
        for old, new in zip(rows, result):
            self.assertIsNot(old, new)
            self.assertEqual(new["id"], old["id"])
            self.assertEqual(new["path"], old.get("path", old["id"]))
        self.assertNotIn("path", rows[-1])
        self.assertEqual(rows[0]["name"], "scratch")

    def test_custom_names_under_one_parent_use_leaf_then_id(self):
        app = Mock()
        rows = [{"id": "one", "name": "Demo", "path": "/work/a"},
                {"id": "two", "name": "Demo", "path": "/work/b"}]
        app._adapter.return_value.list_workspaces.return_value = rows
        self.assertEqual([r["name"] for r in NodeApp.list_workspaces(app, "codex")], ["Demo · a", "Demo · b"])
        rows[1]["path"] = "/work/a"
        self.assertEqual([r["name"] for r in NodeApp.list_workspaces(app, "codex")], ["Demo · one", "Demo · two"])

    def test_unique_opaque_id_is_not_a_local_directory(self):
        app = Mock()
        rows = [{"id": "ws", "name": "Fixture"}, {"id": "id", "name": "Project", "path": "/src"}]
        app._adapter.return_value.list_workspaces.return_value = rows
        self.assertEqual(NodeApp.list_workspaces(app, "codex"), rows)
