import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class ProtectedRoutes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.yaml"
        settings = patch.multiple(
            app, CONFIG_PATH=str(self.path), BACKUP_DIR=str(self.path.parent / "backups"),
            SELF_ROUTE_NAME="augury-pm", SELF_UPSTREAM_HOST="augury-pm",
        )
        settings.start()
        self.addCleanup(settings.stop)
        self.path.write_text("""routes:
  - from: https://first.example.org
    to: http://first
  - name: augury-pm
    from: https://private.example.org
    to: http://custom:8080
    policy:
      allow:
        or:
          - email:
              is: admin@example.org
  - from: https://last.example.org
    to: http://last
""")
        self.client = app.app.test_client()
        self.original = self.path.read_bytes()

    def post(self, path, **fields):
        data = {"from": "https://changed.example.org", "to": "http://changed",
                "token": app.FORM_TOKEN, "h": app.load()[1], **fields}
        return self.client.post("/route/" + path, data=data).status_code

    def test_hidden_and_inaccessible(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("2 editable routes", page)
        self.assertIn("/route/2", page)
        for value in ("private.example.org", "admin@example.org", "/route/1"):
            self.assertNotIn(value, page)
        self.assertEqual(self.client.get("/route/1").status_code, 404)
        for path in ("1", "1/delete", "1/move/up", "1/move/down", "0/move/down", "2/move/up"):
            with self.subTest(path=path):
                self.assertEqual(self.post(path), 404)
                self.assertEqual(self.path.read_bytes(), self.original)

    def test_reserved_targets(self):
        for path in ("new", "2"):
            self.assertEqual(self.post(path, extra="name: augury-pm"), 400)
            self.assertEqual(self.post(path, to="http://other\nhttp://AUGURY-PM.:8080"), 400)
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_custom_host(self):
        with patch.object(app, "SELF_UPSTREAM_HOST", "custom"):
            self.assertTrue(app.is_self_route({"to": "http://custom:8080/"}))
            self.assertFalse(app.is_self_route({"to": "http://custom.example.org"}))

    def test_other_changes_preserve_route(self):
        protected = app.load()[0]["routes"][1]
        self.assertEqual(self.post("2"), 302)
        self.assertEqual(self.post("new", to="http://added"), 302)
        self.assertEqual(self.post("3/move/up"), 302)
        self.assertEqual(self.post("0/delete"), 302)
        routes = app.load()[0]["routes"]
        self.assertEqual(routes[0], protected)
        self.assertEqual([r["to"] for r in routes[1:]], ["http://added", "http://changed"])
