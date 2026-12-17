"""http_ka9q probe: ka9q-web 2.91 serves /version.json and / only."""
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'lib'))

from sigmond.environment import DeclaredKa9qWeb, Environment
from sigmond.discovery import http_ka9q


def _env():
    return Environment(ka9q_webs=[DeclaredKa9qWeb(id="w", host="h", port=8081)])


def _opener(routes):
    seen = []

    def urlopen(url, timeout):
        seen.append(url)
        path = "/" + url.split("/", 3)[3]
        if path not in routes:
            raise urllib.error.URLError("404")
        return io.BytesIO(routes[path].encode())
    urlopen.seen = seen
    return urlopen


class ProbeTests(unittest.TestCase):

    def _probe(self, routes):
        u = _opener(routes)
        obs = http_ka9q.probe(_env(), urlopen=u)
        return obs[0], u

    def test_probe_accepts_version_json(self):
        o, u = self._probe({"/version.json": json.dumps({"version": "2.91"})})
        self.assertTrue(o.ok)
        self.assertEqual(o.fields.get("version"), "2.91")
        self.assertTrue(u.seen[0].endswith("/version.json"))

    def test_version_json_without_version_is_still_present(self):
        o, _ = self._probe({"/version.json": "{}"})
        self.assertTrue(o.ok)

    def test_version_json_must_be_an_object(self):
        o, _ = self._probe({"/version.json": "[1, 2]"})
        self.assertFalse(o.ok)

    def test_probe_falls_back_to_root_page(self):
        o, _ = self._probe({"/": "<html><title>KA9Q-Web</title></html>"})
        self.assertTrue(o.ok)

    def test_probe_falls_back_to_status_for_old_servers(self):
        o, _ = self._probe({"/status.json": json.dumps(
            {"version": "2.5", "name": "x"})})
        self.assertTrue(o.ok)
        self.assertEqual(o.fields["version"], "2.5")

    def test_nothing_answers_is_not_ok(self):
        o, _ = self._probe({})
        self.assertFalse(o.ok)


if __name__ == "__main__":
    unittest.main()
