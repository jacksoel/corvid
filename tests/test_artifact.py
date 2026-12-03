import unittest

from corvid import artifact


class ArtifactFromText(unittest.TestCase):
    def test_home_path_is_normalised(self):
        arts = artifact.from_text("look at ~/.config/searxng/settings.yml")
        self.assertIn(("file", "$HOME/.config/searxng/settings.yml"), arts)

    def test_unit_wins_over_bare_file(self):
        arts = artifact.from_text("restart greenlight-gui.service")
        self.assertEqual(arts[0], ("unit", "greenlight-gui.service"))
        self.assertNotIn(("file", "greenlight-gui.service"), arts)

    def test_python_attribute_is_not_a_unit(self):
        self.assertFalse([a for a in artifact.from_text("os.path.join(x)") if a[0] == "unit"])

    def test_port(self):
        self.assertIn(("port", "8080"), artifact.from_text("searxng listens on port 8080"))

    def test_pseudo_paths_are_dropped(self):
        self.assertEqual([], [a for a in artifact.from_text("send it to /dev/null") if a[0] == "file"])

    def test_url_kept_whole(self):
        arts = artifact.from_text("see https://example.com/a/b for the docs")
        self.assertEqual(arts[0], ("url", "https://example.com/a/b"))


class ArtifactFromCall(unittest.TestCase):
    def test_read_file_primary_is_the_path(self):
        arts = artifact.from_call("read_file", {"path": "/etc/hosts"})
        self.assertEqual(arts[0], ("file", "/etc/hosts"))

    def test_terminal_extracts_from_command(self):
        arts = artifact.from_call("terminal", {"command": "systemctl --user status greenlight-gui.service"})
        self.assertEqual(arts[0], ("unit", "greenlight-gui.service"))

    def test_search_query_is_canonical(self):
        arts = artifact.from_call("search_files", {"pattern": "port|8080", "path": "/etc"})
        self.assertEqual(arts[0], ("query", "port 8080@/etc"))

    def test_skill_view(self):
        arts = artifact.from_call("skill_view", {"name": "hermes-agent"})
        self.assertEqual(arts, [("skill", "hermes-agent")])


if __name__ == "__main__":
    unittest.main()
