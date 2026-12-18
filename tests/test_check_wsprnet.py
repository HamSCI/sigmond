"""smd check's wsprnet line: do this station's WSPR spots reach wsprnet?

Dec 17-18 2026: wd30 stored nothing for 16 h, wsprnet lost every proxied
station, and their operators rebooted healthy stations.  This line says where
the delay is."""
import io
import json
import unittest

from sigmond.commands import check
from sigmond.commands.check import ABSENT, OK, WAIT, Line

from tests.check_fakes import NOW, make_env

H = 3600


def env_with(got, reporters=('N6GN4',), host='wd30.wsprdaemon.org', **kw):
    def ask(rs):
        if isinstance(got, Exception):
            raise got
        return host, got
    return make_env(wspr_reporters=lambda: list(reporters), wsprnet=ask, **kw)


class WsprnetLineTests(unittest.TestCase):
    def test_spots_reaching_wsprnet_is_ok(self):
        line = check.wsprnet_line(env_with({'N6GN4': (NOW - 120, NOW - 600)}))
        self.assertEqual(line.mark, OK)
        self.assertIn('via wd30', line.text)

    def test_wsprnet_behind_names_the_server_not_the_station(self):
        line = check.wsprnet_line(env_with({'N6GN4': (NOW - 120, NOW - 120 - 6 * H)}))
        self.assertEqual(line.mark, WAIT)
        self.assertIn('wsprnet is 6 h behind for N6GN4', line.text)
        self.assertIn('not on this station', line.text)

    def test_the_reporter_furthest_behind_speaks(self):
        got = {'A': (NOW - 60, NOW - 60 - 2 * H), 'B': (NOW - 60, NOW - 60 - 9 * H)}
        line = check.wsprnet_line(env_with(got, reporters=('A', 'B')))
        self.assertIn('9 h behind for B (and 1 other reporter)', line.text)

    def test_nothing_stored_on_wsprdaemon_org(self):
        line = check.wsprnet_line(env_with({'N6GN4': (NOW - 16 * H, NOW - 16 * H)}))
        self.assertEqual(line.mark, WAIT)
        self.assertIn('stored no spot from N6GN4 since', line.text)
        none = check.wsprnet_line(env_with({}))
        self.assertIn('stored no spot from N6GN4 in 2 days', none.text)

    def test_merged_site_is_not_judged(self):
        line = check.wsprnet_line(env_with({'KPH1': (NOW - 60, None)}, reporters=('KPH1',)))
        self.assertEqual(line.mark, ABSENT)

    def test_no_server_answers_is_a_wait_not_a_fail(self):
        line = check.wsprnet_line(env_with(check.WsprnetUnanswered('wd30: timed out')))
        self.assertEqual(line.mark, WAIT)
        self.assertIn('wd30: timed out', line.text)

    def test_absent_without_wspr(self):
        self.assertIsNone(check.wsprnet_line(env_with({}, installed=lambda n: False)))
        self.assertIsNone(check.wsprnet_line(env_with({}, reporters=())))


class AskWsprnetTests(unittest.TestCase):
    def test_first_server_that_answers_wins_and_zero_is_none(self):
        tried = []

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(url, timeout):
            tried.append(url.split('/')[2])
            if url.startswith('http://wd30'):
                raise OSError('refused')
            return Resp(json.dumps({'data': [['N6GN4', 100, 0]]}).encode())
        host, got = check.ask_wsprnet(['N6GN4'], urlopen=urlopen)
        self.assertEqual(tried, ['wd30.wsprdaemon.org', 'wd20.wsprdaemon.org'])
        self.assertEqual((host, got), ('wd20.wsprdaemon.org', {'N6GN4': (100, None)}))

    def test_all_servers_down_raises(self):
        def urlopen(url, timeout):
            raise OSError('down')
        with self.assertRaises(check.WsprnetUnanswered):
            check.ask_wsprnet(['N6GN4'], urlopen=urlopen)

    def test_query_refuses_a_reporter_that_could_inject(self):
        q = check.wsprnet_query(["AC0G/B4", "X') OR 1=1 --"])
        self.assertIn("'AC0G/B4'", q)
        self.assertNotIn('OR 1=1', q)
        with self.assertRaises(ValueError):
            check.wsprnet_query(["'"])


if __name__ == '__main__':
    unittest.main()
