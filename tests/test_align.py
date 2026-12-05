"""Tests for sigmond.align — no test touches the network."""
import http.client
import io
import json
import unittest
import urllib.error

from sigmond import align

MANIFEST = """image_version: v3.53
appliance_commit: 4a92fbdbcce497035994e76636689d84f7ffe967
appliance_tag: v3.53

components (live):
    sigmond          daba1f6
    hf-timestd       5c8196d
    ka9q-radio       401992c
    ka9q-python      72ce2a2
    hs-uploader      1111111
    psk-recorder     2222222
    wspr-recorder    3333333
    mag-recorder     4444444
    hamsci-dsp       5555555
    station-web      6666666
    gpsdo-monitor    7777777
"""


def release_json(tag="v3.53", with_manifest=True):
    assets = [{"name": f"sigmond-appliance-{tag}-20260924.sha256",
               "browser_download_url": "https://example/sha"}]
    if with_manifest:
        assets.append({"name": f"sigmond-appliance-{tag}-20260924.manifest.txt",
                       "browser_download_url": "https://example/manifest"})
    return json.dumps({"tag_name": tag, "assets": assets}).encode()


class FakeUrlopen:
    """Answers by URL; records every URL asked for."""
    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __call__(self, url, timeout=None):
        self.seen.append(url)
        body = self.routes.get(url)
        if body is None:
            raise OSError(f"no route for {url}")
        return io.BytesIO(body)


class FetchReleaseTests(unittest.TestCase):
    def test_latest_release_parses_manifest(self):
        fake = FakeUrlopen({align.RELEASES_API + "/latest": release_json(),
                            "https://example/manifest": MANIFEST.encode()})
        rel = align.fetch_release(urlopen=fake)
        self.assertEqual(rel.tag, "v3.53")
        self.assertEqual(rel.appliance_commit, "4a92fbdbcce497035994e76636689d84f7ffe967")
        self.assertEqual(rel.components["hf-timestd"], "5c8196d")
        self.assertEqual(len(rel.components), 11)

    def test_named_release_uses_the_tags_endpoint(self):
        fake = FakeUrlopen({align.RELEASES_API + "/tags/v3.51": release_json("v3.51"),
                            "https://example/manifest": MANIFEST.replace("v3.53", "v3.51").encode()})
        align.fetch_release("v3.51", urlopen=fake)
        self.assertIn(align.RELEASES_API + "/tags/v3.51", fake.seen)

    def test_release_without_manifest_asset_refuses(self):
        fake = FakeUrlopen({align.RELEASES_API + "/latest": release_json(with_manifest=False)})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=fake)
        self.assertIn("manifest", str(cm.exception))

    def test_untrustworthy_manifest_refuses(self):
        thin = "components (live):\n    sigmond daba1f6\n"
        fake = FakeUrlopen({align.RELEASES_API + "/latest": release_json(),
                            "https://example/manifest": thin.encode()})
        with self.assertRaises(align.LookupError_):
            align.fetch_release(urlopen=fake)

    def test_network_failure_refuses(self):
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=FakeUrlopen({}))
        self.assertIn("could not reach", str(cm.exception))

    def test_malformed_component_name_refuses(self):
        bad = MANIFEST.replace("sigmond ", "sig!mond ", 1)
        fake = FakeUrlopen({align.RELEASES_API + "/latest": release_json(),
                            "https://example/manifest": bad.encode()})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=fake)
        self.assertIn("malformed", str(cm.exception))

    def test_malformed_sha_refuses(self):
        bad = MANIFEST.replace("daba1f6", "ZZZZZZZ")
        fake = FakeUrlopen({align.RELEASES_API + "/latest": release_json(),
                            "https://example/manifest": bad.encode()})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=fake)
        self.assertIn("malformed", str(cm.exception))

    def test_invalid_release_tag_refuses_before_building_a_url(self):
        fake = FakeUrlopen({})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release("not-a-tag", urlopen=fake)
        self.assertIn("not a release tag", str(cm.exception))
        self.assertEqual(fake.seen, [])

    def test_latest_release_with_a_malformed_tag_name_refuses(self):
        for bad in ("v3.53/../x", "latest", "", "v3"):
            fake = FakeUrlopen({align.RELEASES_API + "/latest": release_json(bad),
                                "https://example/manifest": MANIFEST.encode()})
            with self.assertRaises(align.LookupError_) as cm:
                align.fetch_release(urlopen=fake)
            self.assertIn("not a release tag", str(cm.exception))

    def test_preamble_tag_mismatch_refuses(self):
        mismatched = MANIFEST.replace("appliance_tag: v3.53", "appliance_tag: v9.99")
        fake = FakeUrlopen({align.RELEASES_API + "/latest": release_json(),
                            "https://example/manifest": mismatched.encode()})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=fake)
        self.assertIn("v9.99", str(cm.exception))


class _Page(io.BytesIO):
    """A response whose final URL differs from the one asked for (a redirect)."""
    def __init__(self, body, final_url):
        super().__init__(body)
        self._final = final_url

    def geturl(self):
        return self._final


def _api_rate_limited(url, timeout=None):
    import email.message
    hdrs = email.message.Message()
    hdrs["X-RateLimit-Remaining"] = "0"
    raise urllib.error.HTTPError(url, 403, "Forbidden", hdrs, io.BytesIO(b"API rate limit exceeded"))


def _assets_html(*tags_and_names, slug="HamSCI/sigmond"):
    return "".join(
        f'<a href="/{slug}/releases/download/{t}/{n}" rel="nofollow">'
        for t, n in tags_and_names).encode()


class WebFallbackTests(unittest.TestCase):
    """When the API refuses for its rate limit, align reads the release from
    github.com's own pages: the /releases/latest redirect names the tag, and
    the release's asset list names the manifest (N8UR, 2026-11-15)."""
    WEB = "https://github.com/HamSCI/sigmond/releases"
    DL = "https://github.com/HamSCI/sigmond/releases/download/v3.53/"

    def opener(self, latest="v3.53", assets=None, api=_api_rate_limited, manifest=MANIFEST):
        seen = []
        if assets is None:
            assets = _assets_html(("v3.53", "sigmond-appliance-v3.53-20260924-release.sha256"),
                                  ("v3.53", "sigmond-appliance-v3.53-20260924-release.manifest.txt"))

        def op(url, timeout=None):
            seen.append(url)
            if url.startswith(align.RELEASES_API):
                return api(url, timeout)
            if url == self.WEB + "/latest":
                return _Page(b"<html>", f"{self.WEB}/tag/{latest}")
            if url == f"{self.WEB}/expanded_assets/{latest}":
                return _Page(assets, url)
            if url == self.DL + "sigmond-appliance-v3.53-20260924-release.manifest.txt":
                return _Page(manifest.encode(), url)
            raise OSError(f"no route for {url}")
        op.seen = seen
        return op

    def test_rate_limited_api_falls_back_to_the_release_pages(self):
        op = self.opener()
        rel = align.fetch_release(urlopen=op)
        self.assertEqual(rel.tag, "v3.53")
        self.assertEqual(rel.components["hf-timestd"], "5c8196d")
        self.assertIn(self.WEB + "/latest", op.seen)

    def test_other_api_failures_do_not_fall_back(self):
        def api_500(url, timeout=None):
            raise urllib.error.HTTPError(url, 500, "Internal Server Error", {}, io.BytesIO(b""))
        op = self.opener(api=api_500)
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=op)
        self.assertIn("HTTP 500", str(cm.exception))
        self.assertFalse([u for u in op.seen if u.startswith(self.WEB)])

    def test_a_named_tag_must_be_the_latest_without_the_api(self):
        # Only /latest proves a release is neither draft nor prerelease.
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release("v3.51", urlopen=self.opener())
        self.assertIn("rate limit", str(cm.exception))
        self.assertIn("v3.51", str(cm.exception))

    def test_a_named_tag_equal_to_the_latest_works(self):
        self.assertEqual(align.fetch_release("v3.53", urlopen=self.opener()).tag, "v3.53")

    def test_redirect_to_no_release_tag_refuses(self):
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=self.opener(latest="v3.53/../x"))
        self.assertIn("rate limit", str(cm.exception))
        self.assertIn("not a release", str(cm.exception))

    def test_asset_list_must_name_exactly_one_manifest(self):
        none = _assets_html(("v3.53", "sigmond-appliance-v3.53-20260924-release.sha256"))
        two = _assets_html(("v3.53", "a.manifest.txt"), ("v3.53", "b.manifest.txt"))
        other_tag = _assets_html(("v3.52", "sigmond-appliance-v3.52-release.manifest.txt"))
        for assets in (none, two, other_tag):
            with self.assertRaises(align.LookupError_) as cm:
                align.fetch_release(urlopen=self.opener(assets=assets))
            self.assertIn("manifests, not one", str(cm.exception))

    def test_the_fallback_keeps_the_manifest_checks(self):
        bad = MANIFEST.replace("appliance_tag: v3.53", "appliance_tag: v9.99")
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=self.opener(manifest=bad))
        self.assertIn("v9.99", str(cm.exception))


class GetErrorTests(unittest.TestCase):
    """align._get narrows what it catches, and names rate limits and HTTP
    status codes instead of flattening everything to 'could not reach'."""

    def test_rate_limit_names_the_limit_and_reset(self):
        import email.message

        hdrs = email.message.Message()
        hdrs["X-RateLimit-Remaining"] = "0"
        hdrs["X-RateLimit-Reset"] = "1790306100"  # 2026-09-25 03:15:00 UTC

        def fake(url, timeout=None):
            raise urllib.error.HTTPError(url, 403, "Forbidden", hdrs, io.BytesIO(b"rate limit"))

        with self.assertRaises(align.LookupError_) as cm:
            align._get("https://api.github.com/x", fake, 5.0)
        msg = str(cm.exception)
        self.assertIn("rate limit", msg.lower())
        self.assertIn("03:15Z", msg)

    def test_404_on_tags_reports_no_such_release(self):
        def fake(url, timeout=None):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))

        with self.assertRaises(align.LookupError_) as cm:
            align._get(align.RELEASES_API + "/tags/v9.99", fake, 5.0)
        self.assertIn("no such release: v9.99", str(cm.exception))

    def test_other_http_error_names_the_status(self):
        def fake(url, timeout=None):
            raise urllib.error.HTTPError(url, 500, "Internal Server Error", {}, io.BytesIO(b""))

        with self.assertRaises(align.LookupError_) as cm:
            align._get("https://api.github.com/x", fake, 5.0)
        self.assertIn("HTTP 500", str(cm.exception))

    def test_network_error_is_could_not_reach(self):
        def fake(url, timeout=None):
            raise urllib.error.URLError("no route")

        with self.assertRaises(align.LookupError_) as cm:
            align._get("https://api.github.com/x", fake, 5.0)
        self.assertIn("could not reach", str(cm.exception))

    def test_programming_error_propagates(self):
        def fake(url, timeout=None):
            raise TypeError("boom")

        with self.assertRaises(TypeError):
            align._get("https://api.github.com/x", fake, 5.0)


def rel(**over):
    comps = {"sigmond": "daba1f6", "hf-timestd": "5c8196d", "ka9q-radio": "401992c"}
    comps.update(over)
    return align.Release(tag="v3.53", manifest_text="", appliance_commit=None, components=comps)


class PlanTests(unittest.TestCase):
    def test_all_current(self):
        plan = align.plan_align(rel(), {"sigmond": "daba1f6aa", "hf-timestd": "5c8196d",
                                        "ka9q-radio": "401992cdecaa"}, {})
        self.assertEqual({i.status for i in plan}, {"current"})

    def test_move_and_order_sigmond_first(self):
        plan = align.plan_align(rel(), {"sigmond": "459bee6", "hf-timestd": "4595c00",
                                        "ka9q-radio": "401992c"}, {})
        self.assertEqual(plan[0].component, "sigmond")
        self.assertEqual([i.status for i in plan[:2]], ["move", "move"])

    def test_dirty_checkout_that_would_move_refuses(self):
        plan = align.plan_align(rel(), {"sigmond": "daba1f6", "hf-timestd": "4595c00",
                                        "ka9q-radio": "401992c"}, {"hf-timestd": True})
        item = next(i for i in plan if i.component == "hf-timestd")
        self.assertEqual(item.status, "refuse")
        self.assertIn("uncommitted", item.note)

    def test_dirty_but_current_is_not_refused(self):
        plan = align.plan_align(rel(), {"sigmond": "daba1f6", "hf-timestd": "5c8196d",
                                        "ka9q-radio": "401992c"}, {"hf-timestd": True})
        self.assertEqual(next(i for i in plan if i.component == "hf-timestd").status, "current")

    def test_radiod_move_has_no_special_note(self):
        # Fix round 1 / M6: the stale "--apply will not move it" note is
        # gone now that Plan 2b actually rebuilds radiod when it moves
        # (the dry run's own REBUILDS/RESTARTS line, in bin/smd, carries
        # that information instead — see test_align_cli.py).
        plan = align.plan_align(rel(), {"sigmond": "daba1f6", "hf-timestd": "5c8196d",
                                        "ka9q-radio": "deb7bdd"}, {})
        item = next(i for i in plan if i.component == "ka9q-radio")
        self.assertEqual(item.status, "move")
        self.assertEqual(item.note, "")

    def test_missing_and_stray(self):
        plan = align.plan_align(rel(), {"sigmond": "daba1f6", "ka9q-radio": "401992c",
                                        "codar-sounder": "eeeeeee"}, {})
        by = {i.component: i.status for i in plan}
        self.assertEqual(by["hf-timestd"], "missing")
        self.assertEqual(by["codar-sounder"], "stray")
        self.assertEqual(plan[-1].component, "codar-sounder")

    def test_unreadable_head_is_a_refusal_not_a_move(self):
        plan = align.plan_align(rel(), {"sigmond": "daba1f6", "hf-timestd": None,
                                        "ka9q-radio": "401992c"}, {})
        self.assertEqual(next(i for i in plan if i.component == "hf-timestd").status, "refuse")

    # --- Final review ---

    def test_libraries_move_before_their_consumers(self):
        r = align.Release(tag="v3.53", manifest_text="", appliance_commit=None,
                          components={"codar-sounder": "aaaaaaa", "hf-tec": "bbbbbbb",
                                      "ka9q-python": "ccccccc", "sigmond": "ddddddd"})
        plan = align.plan_align(r, {"codar-sounder": "1111111", "hf-tec": "2222222",
                                    "ka9q-python": "3333333", "sigmond": "4444444"}, {})
        self.assertEqual([i.component for i in plan],
                         ["sigmond", "ka9q-python", "codar-sounder", "hf-tec"])

    def test_libraries_first_keeps_its_own_order(self):
        comps = {n: "aaaaaaa" for n in ("hs-uploader", "callhash", "hamsci-dsp",
                                        "ka9q-python", "aardvark", "sigmond")}
        r = align.Release(tag="v3.53", manifest_text="", appliance_commit=None, components=comps)
        plan = align.plan_align(r, {n: "1111111" for n in comps}, {})
        self.assertEqual([i.component for i in plan],
                         ["sigmond", "ka9q-python", "hamsci-dsp", "callhash", "hs-uploader",
                          "aardvark"])

    def test_uvlock_only_dirt_is_planned_as_a_move_with_a_note(self):
        plan = align.plan_align(rel(), {"sigmond": "daba1f6", "hf-timestd": "4595c00",
                                        "ka9q-radio": "401992c"}, {"hf-timestd": ["uv.lock"]})
        item = next(i for i in plan if i.component == "hf-timestd")
        self.assertEqual(item.status, "move")
        self.assertIn("uv.lock will be reset", item.note)

    def test_uvlock_plus_pin_dirt_is_still_uvlock_only(self):
        plan = align.plan_align(rel(), {"sigmond": "daba1f6", "hf-timestd": "4595c00",
                                        "ka9q-radio": "401992c"},
                                {"hf-timestd": [".pin", "uv.lock"]})
        self.assertEqual(next(i for i in plan if i.component == "hf-timestd").status, "move")

    def test_other_listed_dirt_refuses(self):
        plan = align.plan_align(rel(), {"sigmond": "daba1f6", "hf-timestd": "4595c00",
                                        "ka9q-radio": "401992c"},
                                {"hf-timestd": ["uv.lock", "src/x.py"]})
        item = next(i for i in plan if i.component == "hf-timestd")
        self.assertEqual(item.status, "refuse")
        self.assertIn("uncommitted", item.note)

    def test_an_empty_dirt_list_is_clean(self):
        plan = align.plan_align(rel(), {"sigmond": "daba1f6", "hf-timestd": "4595c00",
                                        "ka9q-radio": "401992c"}, {"hf-timestd": []})
        item = next(i for i in plan if i.component == "hf-timestd")
        self.assertEqual((item.status, item.note), ("move", ""))


import hashlib


class ProbeTests(unittest.TestCase):
    def test_github_slug(self):
        self.assertEqual(align.github_slug("https://github.com/ka9q/ka9q-radio"), "ka9q/ka9q-radio")
        self.assertEqual(align.github_slug("https://github.com/HamSCI/sigmond.git/"), "HamSCI/sigmond")
        self.assertIsNone(align.github_slug("https://gitlab.com/x/y"))

    def test_commit_distance(self):
        url = "https://api.github.com/repos/HamSCI/hf-timestd/compare/4595c00...5c8196d?per_page=1"
        body = json.dumps({"ahead_by": 20, "behind_by": 0,
                           "files": [{}] * 22}).encode()
        got = align.commit_distance("HamSCI/hf-timestd", "4595c00", "5c8196d",
                                    urlopen=FakeUrlopen({url: body}))
        self.assertEqual(got, {"ahead": 20, "behind": 0, "files": 22})

    def test_commit_distance_files_absent_is_unknown_not_zero(self):
        url = "https://api.github.com/repos/HamSCI/hf-timestd/compare/4595c00...5c8196d?per_page=1"
        body = json.dumps({"ahead_by": 20, "behind_by": 0}).encode()  # no 'files' key
        got = align.commit_distance("HamSCI/hf-timestd", "4595c00", "5c8196d",
                                    urlopen=FakeUrlopen({url: body}))
        self.assertIsNone(got["files"])

    def test_commit_distance_reads_the_counts_from_a_reply_cut_at_the_cap(self):
        # A big move's compare carries every file's patch and outgrows _MAX_BODY
        # (55287e41...ab7beebb: 1.13 MB, 148 files).  The counts come first in
        # the reply; the file count is lost with the cut, and says so (None).
        url = "https://api.github.com/repos/HamSCI/sigmond/compare/55287e4...ab7beeb?per_page=1"
        head = json.dumps({"status": "diverged", "ahead_by": 147, "behind_by": 1,
                           "total_commits": 147, "commits": [{"commit": {"message": "x"}}],
                           "files": [{"filename": "f%d" % i, "patch": "+" * 9000}
                                     for i in range(200)]}).encode()
        self.assertGreater(len(head), align._MAX_BODY)
        got = align.commit_distance("HamSCI/sigmond", "55287e4", "ab7beeb",
                                    urlopen=FakeUrlopen({url: head}))
        self.assertEqual(got, {"ahead": 147, "behind": 1, "files": None})

    def test_commit_distance_cut_reply_ignores_counts_quoted_in_a_message(self):
        # A commit message that quotes "ahead_by": 5 arrives with escaped quotes, so
        # it never passes for the real field.
        url = "https://api.github.com/repos/HamSCI/sigmond/compare/a...b?per_page=1"
        body = json.dumps({"base_commit": {"commit": {"message": 'saw "ahead_by": 5 and ahead_by: 6'}},
                           "ahead_by": 2, "behind_by": 3,
                           "files": [{"patch": "+" * (align._MAX_BODY + 10)}]}).encode()
        got = align.commit_distance("HamSCI/sigmond", "a", "b", urlopen=FakeUrlopen({url: body}))
        self.assertEqual(got, {"ahead": 2, "behind": 3, "files": None})

    def test_commit_distance_cut_reply_needs_both_counts(self):
        url = "https://api.github.com/repos/HamSCI/sigmond/compare/a...b?per_page=1"
        body = json.dumps({"ahead_by": 2,
                           "files": [{"patch": "+" * (align._MAX_BODY + 10)}]}).encode()
        got = align.commit_distance("HamSCI/sigmond", "a", "b", urlopen=FakeUrlopen({url: body}))
        self.assertIn("error", got)

    def test_commit_distance_reply_without_counts_is_an_error(self):
        url = "https://api.github.com/repos/HamSCI/sigmond/compare/a...b?per_page=1"
        got = align.commit_distance("HamSCI/sigmond", "a", "b",
                                    urlopen=FakeUrlopen({url: b'{"status": "ahe'}))
        self.assertIn("error", got)

    def test_commit_distance_failure_is_reported_not_raised(self):
        got = align.commit_distance("HamSCI/x", "a", "b", urlopen=FakeUrlopen({}))
        self.assertIn("error", got)

    # --- The dry run folds a point release, as the apply does -------------

    def test_live_only_files_names_what_the_station_carries_past_the_pin(self):
        # compare/<target>...<live>: GitHub lists the files changed from the merge
        # base to live, so exactly the station's own commits past the pin.
        url = "https://api.github.com/repos/HamSCI/sigmond/compare/ab7beeb...55287e4?per_page=1"
        body = json.dumps({"ahead_by": 1, "behind_by": 9,
                           "files": [{"filename": "release/components.toml"}]}).encode()
        fake = FakeUrlopen({url: body})
        got = align.live_only_files("HamSCI/sigmond", "ab7beeb", "55287e4", urlopen=fake)
        self.assertEqual(got, {"release/components.toml"})
        self.assertEqual(fake.seen, [url])

    def test_live_only_files_unknown_when_github_lists_no_files(self):
        url = "https://api.github.com/repos/HamSCI/sigmond/compare/a...b?per_page=1"
        body = json.dumps({"ahead_by": 1, "behind_by": 1}).encode()
        self.assertIsNone(align.live_only_files("HamSCI/sigmond", "a", "b",
                                                urlopen=FakeUrlopen({url: body})))

    def test_live_only_files_unknown_when_github_fails(self):
        self.assertIsNone(align.live_only_files("HamSCI/sigmond", "a", "b",
                                                urlopen=FakeUrlopen({})))

    def test_folds_point_release_only_for_the_release_list_alone(self):
        self.assertTrue(align.folds_point_release({"release/components.toml"}))
        self.assertFalse(align.folds_point_release({"release/components.toml", "bin/smd"}))
        self.assertFalse(align.folds_point_release({"bin/smd"}))
        self.assertFalse(align.folds_point_release(set()))
        self.assertFalse(align.folds_point_release(None))

    def test_image_file_drift(self):
        good, stale = b"#!/bin/bash\nnew\n", b"#!/bin/bash\nold\n"
        routes = {f"{align.RAW_BASE}/v3.53/sigmond-location-check": good}
        got = {d["path"]: d["status"] for d in align.image_file_drift(
            "v3.53", read_local={"/usr/local/sbin/sigmond-location-check": stale}.get,
            urlopen=FakeUrlopen(routes))}
        self.assertEqual(got, {"/usr/local/sbin/sigmond-location-check": "differs"})
        got = {d["path"]: d["status"] for d in align.image_file_drift(
            "v3.53", read_local=lambda p: None, urlopen=FakeUrlopen(routes))}
        self.assertEqual(got["/usr/local/sbin/sigmond-location-check"], "absent")
        # site-timing lives in sigmond since 2026-11-15; never fetched from the appliance
        self.assertNotIn("/usr/local/sbin/sigmond-site-timing", got)

    def test_image_file_unreachable_is_unknown(self):
        got = align.image_file_drift("v3.53", read_local=lambda p: b"x", urlopen=FakeUrlopen({}))
        self.assertEqual({d["status"] for d in got}, {"unknown"})

    def test_recorded_release(self):
        import tempfile, os
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("v3.36\n")
        try:
            self.assertEqual(align.recorded_release(f.name), "v3.36")
        finally:
            os.unlink(f.name)
        self.assertIsNone(align.recorded_release("/nonexistent/version"))


class DraftTests(unittest.TestCase):
    def test_draft_or_prerelease_refuses(self):
        for flag in ("draft", "prerelease"):
            meta = json.loads(release_json())
            meta[flag] = True
            fake = FakeUrlopen({align.RELEASES_API + "/latest": json.dumps(meta).encode(),
                                "https://example/manifest": MANIFEST.encode()})
            with self.assertRaises(align.LookupError_) as cm:
                align.fetch_release(urlopen=fake)
            self.assertIn("not blessed", str(cm.exception))


def mv(name, live, target, note=""):
    return align.Item(name, "move", live, target, note)


class ClassifyTests(unittest.TestCase):
    def anc(self, table):
        return lambda name, a, b: table.get((name, a, b), False)

    def test_forward(self):
        out = align.classify([mv("hf-tec", "a1", "b2")], self.anc({("hf-tec", "a1", "b2"): True}))
        self.assertEqual(out[0].status, "forward")

    def test_ahead_is_left(self):
        out = align.classify([mv("sigmond", "c3", "b2")], self.anc({("sigmond", "b2", "c3"): True}))
        self.assertEqual(out[0].status, "ahead")
        self.assertIn("--allow-rollback", out[0].note)

    def test_diverged(self):
        out = align.classify([mv("x", "a1", "b2")], self.anc({}))
        self.assertEqual(out[0].status, "diverged")

    # A point release (vN.M.P) sits on release/vN.M, off main: the next full release's sigmond
    # is not its descendant.  When every commit the station has past the target changes the
    # release list alone, the move drops nothing but the list, and the full release carries it.
    def test_sigmond_point_release_folds_into_the_full_release(self):
        out = align.classify([mv("sigmond", "p7", "m96")], self.anc({}),
                             folds_in=lambda name, live, target: True)
        self.assertEqual(out[0].status, "forward")
        self.assertIn("point release", out[0].note)

    def test_sigmond_divergence_beyond_the_list_stays_diverged(self):
        out = align.classify([mv("sigmond", "p7", "m96")], self.anc({}),
                             folds_in=lambda name, live, target: False)
        self.assertEqual(out[0].status, "diverged")

    def test_sigmond_fold_check_unknown_stays_diverged(self):
        out = align.classify([mv("sigmond", "p7", "m96")], self.anc({}),
                             folds_in=lambda name, live, target: None)
        self.assertEqual(out[0].status, "diverged")

    def test_fold_applies_to_sigmond_alone(self):
        out = align.classify([mv("hf-tec", "a1", "b2")], self.anc({}),
                             folds_in=lambda name, live, target: True)
        self.assertEqual(out[0].status, "diverged")

    def test_fold_asked_with_live_then_target(self):
        seen = []
        align.classify([mv("sigmond", "p7", "m96")], self.anc({}),
                       folds_in=lambda name, live, target: seen.append((name, live, target)) or True)
        self.assertEqual(seen, [("sigmond", "p7", "m96")])

    def test_unknown_ancestry_refuses(self):
        out = align.classify([mv("x", "a1", "b2")], lambda *a: None)
        self.assertEqual(out[0].status, "refuse")

    def test_classify_preserves_an_items_note(self):
        note = "uv.lock will be reset"
        out = align.classify([mv(align.RADIOD, "a1", "b2", note)],
                             self.anc({(align.RADIOD, "a1", "b2"): True}))
        self.assertEqual(out[0].note, note)

    def test_non_move_items_pass_through(self):
        cur = align.Item("hf-timestd", "current", "5c8196d", "5c8196d")
        self.assertEqual(align.classify([cur], lambda *a: True), [cur])


if __name__ == "__main__":
    unittest.main()


CANDIDATE = MANIFEST.replace("v3.53", "v3.92")


class LoadCandidateTests(unittest.TestCase):
    """`smd align --manifest PATH`: the rig's local manifest, before the bless."""

    def _load(self, text):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sigmond-appliance-v3.92-20261116-release.manifest.txt")
            with open(p, "w") as f:
                f.write(text)
            return align.load_candidate(p), p

    def test_candidate_parses_and_says_so(self):
        rel, path = self._load(CANDIDATE)
        self.assertTrue(rel.candidate)
        self.assertEqual(rel.tag, "v3.92")
        self.assertEqual(rel.appliance_commit, "4a92fbdbcce497035994e76636689d84f7ffe967")
        self.assertEqual(rel.components["hf-timestd"], "5c8196d")
        self.assertEqual(rel.manifest_path, path)
        self.assertEqual(rel.manifest_text, CANDIDATE)

    def test_label_names_a_candidate_not_blessed(self):
        rel, _ = self._load(CANDIDATE)
        self.assertEqual(align.target_label(rel), "CANDIDATE v3.92 (not blessed)")
        blessed = align.Release(tag="v3.91", manifest_text="", appliance_commit=None,
                                components={})
        self.assertEqual(align.target_label(blessed), "blessed v3.91")

    def test_missing_components_block_refuses(self):
        text = CANDIDATE.split("components (live):")[0]
        with self.assertRaises(align.LookupError_) as cm:
            self._load(text)
        self.assertIn("components", str(cm.exception))

    def test_malformed_component_row_refuses(self):
        with self.assertRaises(align.LookupError_) as cm:
            self._load(CANDIDATE.replace("5c8196d", "NOT-A-SHA"))
        self.assertIn("malformed", str(cm.exception))

    def test_bad_tag_refuses(self):
        with self.assertRaises(align.LookupError_):
            self._load(CANDIDATE.replace("v3.92", "v3.92-rc1"))

    def test_no_tag_refuses(self):
        text = "\n".join(l for l in CANDIDATE.splitlines()
                         if not l.startswith(("appliance_tag:", "image_version:")))
        with self.assertRaises(align.LookupError_):
            self._load(text)

    def test_tag_disagreement_refuses(self):
        with self.assertRaises(align.LookupError_):
            self._load(CANDIDATE.replace("image_version: v3.92", "image_version: v3.91"))

    def test_short_appliance_commit_refuses(self):
        with self.assertRaises(align.LookupError_) as cm:
            self._load(CANDIDATE.replace("4a92fbdbcce497035994e76636689d84f7ffe967", "4a92fbd"))
        self.assertIn("appliance_commit", str(cm.exception))

    def test_unreadable_file_refuses(self):
        with self.assertRaises(align.LookupError_):
            align.load_candidate("/nonexistent/candidate.manifest.txt")


# --- Release home (2026-11-20): releases live on HamSCI/sigmond; align falls
# back to the image repo only when HamSCI/sigmond answers "no such release".

S_API = "https://api.github.com/repos/HamSCI/sigmond/releases"
P_API = "https://api.github.com/repos/HamSCI/sigmond-proxmox/releases"
L_API = "https://api.github.com/repos/HamSCI/sigmond-appliance/releases"
S_WEB = "https://github.com/HamSCI/sigmond/releases"
P_WEB = "https://github.com/HamSCI/sigmond-proxmox/releases"


class Router:
    """urlopen by URL.  A route's value is bytes (the body), (bytes, final
    URL) for a redirect, an int (an HTTPError with that code), or an
    exception to raise.  Records every URL asked for."""
    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __call__(self, url, timeout=None):
        self.seen.append(url)
        if url not in self.routes:
            raise OSError(f"no route for {url}")
        v = self.routes[url]
        if isinstance(v, int):
            if v in (403, 429):
                import email.message
                hdrs = email.message.Message()
                hdrs["X-RateLimit-Remaining"] = "0"
                raise urllib.error.HTTPError(url, v, "Forbidden", hdrs,
                                             io.BytesIO(b"API rate limit exceeded"))
            raise urllib.error.HTTPError(url, v, "err", {}, io.BytesIO(b""))
        if isinstance(v, BaseException):
            raise v
        if isinstance(v, tuple):
            return _Page(v[0], v[1])
        return _Page(v, url)


def _rel_json(tag, manifest_url, name=None):
    name = name or f"sigmond-{tag}-20261121-release.manifest.txt"
    return json.dumps({"tag_name": tag, "assets": [
        {"name": name, "browser_download_url": manifest_url}]}).encode()


MANIFEST_V393 = MANIFEST.replace("v3.53", "v3.93")


class ReleaseHomeTests(unittest.TestCase):
    def test_slug_helpers(self):
        self.assertEqual(align.RELEASE_SLUG, "HamSCI/sigmond")
        self.assertEqual(align.PROXMOX_SLUGS,
                         ("HamSCI/sigmond-proxmox", "HamSCI/sigmond-appliance"))
        self.assertEqual(align.releases_api("HamSCI/sigmond"), S_API)
        self.assertEqual(align.releases_web("HamSCI/sigmond-proxmox"), P_WEB)
        self.assertEqual(align.RELEASES_API, S_API)
        self.assertEqual(align.RELEASES_WEB, S_WEB)

    def test_latest_from_sigmond(self):
        r = Router({S_API + "/latest": _rel_json("v3.53", "https://dl/s"),
                    "https://dl/s": MANIFEST.encode()})
        rel = align.fetch_release(urlopen=r)
        self.assertEqual(rel.tag, "v3.53")
        self.assertEqual(rel.source, "HamSCI/sigmond")
        self.assertFalse([u for u in r.seen if "sigmond-proxmox" in u or "sigmond-appliance" in u])

    def test_no_release_on_sigmond_falls_back(self):
        r = Router({S_API + "/latest": 404,
                    P_API + "/latest": _rel_json("v3.93", "https://dl/p"),
                    "https://dl/p": MANIFEST_V393.encode()})
        rel = align.fetch_release(urlopen=r)
        self.assertEqual(rel.tag, "v3.93")
        self.assertEqual(rel.source, "HamSCI/sigmond-proxmox")

    def test_tag_absent_on_sigmond_falls_back(self):
        r = Router({S_API + "/tags/v3.93": 404,
                    P_API + "/tags/v3.93": _rel_json("v3.93", "https://dl/p"),
                    "https://dl/p": MANIFEST_V393.encode()})
        rel = align.fetch_release("v3.93", urlopen=r)
        self.assertEqual((rel.tag, rel.source), ("v3.93", "HamSCI/sigmond-proxmox"))

    def test_proxmox_404_tries_legacy_name(self):
        r = Router({S_API + "/latest": 404, P_API + "/latest": 404,
                    L_API + "/latest": _rel_json("v3.93", "https://dl/l"),
                    "https://dl/l": MANIFEST_V393.encode()})
        rel = align.fetch_release(urlopen=r)
        self.assertEqual(rel.source, "HamSCI/sigmond-appliance")
        self.assertEqual(r.seen[:3], [S_API + "/latest", P_API + "/latest", L_API + "/latest"])

    def test_404_everywhere_refuses_naming_the_repos(self):
        r = Router({S_API + "/tags/v3.10": 404, P_API + "/tags/v3.10": 404,
                    L_API + "/tags/v3.10": 404})
        with self.assertRaises(align.ReleaseNotFound) as cm:
            align.fetch_release("v3.10", urlopen=r)
        self.assertIn("v3.10", str(cm.exception))
        self.assertIn("HamSCI/sigmond-appliance", str(cm.exception))

    def test_network_error_on_sigmond_does_not_fall_back(self):
        # Review Focus 1: a fallback here could aim a v3.94 station at
        # v3.93's latest -- a silent rollback.
        for exc in (urllib.error.URLError("timed out"), TimeoutError("timed out"),
                    http.client.RemoteDisconnected("gone")):
            r = Router({S_API + "/latest": exc,
                        P_API + "/latest": _rel_json("v3.93", "https://dl/p"),
                        "https://dl/p": MANIFEST_V393.encode()})
            with self.assertRaises(align.LookupError_) as cm:
                align.fetch_release(urlopen=r)
            self.assertNotIsInstance(cm.exception, align.ReleaseNotFound)
            self.assertEqual(r.seen, [S_API + "/latest"])

    def test_5xx_on_sigmond_does_not_fall_back(self):
        for code in (500, 502, 503):
            r = Router({S_API + "/latest": code,
                        P_API + "/latest": _rel_json("v3.93", "https://dl/p")})
            with self.assertRaises(align.LookupError_) as cm:
                align.fetch_release(urlopen=r)
            self.assertIn(f"HTTP {code}", str(cm.exception))
            self.assertEqual(r.seen, [S_API + "/latest"])

    def test_manifest_404_on_sigmond_does_not_fall_back(self):
        # The release exists; only its asset is missing.  Not "no such release".
        r = Router({S_API + "/latest": _rel_json("v3.53", S_WEB + "/download/v3.53/m.manifest.txt"),
                    S_WEB + "/download/v3.53/m.manifest.txt": 404,
                    P_API + "/latest": _rel_json("v3.93", "https://dl/p")})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=r)
        self.assertNotIsInstance(cm.exception, align.ReleaseNotFound)
        self.assertFalse([u for u in r.seen if "proxmox" in u])

    def test_web_path_no_release_on_sigmond_falls_back(self):
        # Review Focus 2: API rate-limited, and HamSCI/sigmond has no Release
        # yet, so /releases/latest lands on /releases.  That is "not found".
        name = "sigmond-appliance-v3.93-20261101-release.manifest.txt"
        dl = f"/HamSCI/sigmond-proxmox/releases/download/v3.93/{name}"
        r = Router({S_API + "/latest": 403,
                    S_WEB + "/latest": (b"<html>", S_WEB),
                    P_API + "/latest": 403,
                    P_WEB + "/latest": (b"<html>", P_WEB + "/tag/v3.93"),
                    P_WEB + "/expanded_assets/v3.93":
                        _assets_html(("v3.93", name), slug="HamSCI/sigmond-proxmox"),
                    "https://github.com" + dl: MANIFEST_V393.encode()})
        rel = align.fetch_release(urlopen=r)
        self.assertEqual((rel.tag, rel.source), ("v3.93", "HamSCI/sigmond-proxmox"))

    def test_web_path_404_on_sigmond_falls_back(self):
        # The repo itself answers 404 (sigmond-proxmox before the rename).
        r = Router({S_API + "/latest": 403, S_WEB + "/latest": 404,
                    P_API + "/latest": 403, P_WEB + "/latest": 404,
                    L_API + "/latest": 403,
                    "https://github.com/HamSCI/sigmond-appliance/releases/latest": 503})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=r)
        self.assertNotIsInstance(cm.exception, align.ReleaseNotFound)
        self.assertIn("HTTP 503", str(cm.exception))

    def test_web_path_named_tag_absent_on_sigmond_falls_back(self):
        name = "sigmond-appliance-v3.93-20261101-release.manifest.txt"
        dl = f"/HamSCI/sigmond-proxmox/releases/download/v3.93/{name}"
        r = Router({S_API + "/tags/v3.93": 403,
                    S_WEB + "/latest": (b"<html>", S_WEB + "/tag/v3.94"),
                    S_WEB + "/expanded_assets/v3.93": 404,
                    P_API + "/tags/v3.93": 403,
                    P_WEB + "/latest": (b"<html>", P_WEB + "/tag/v3.93"),
                    P_WEB + "/expanded_assets/v3.93":
                        _assets_html(("v3.93", name), slug="HamSCI/sigmond-proxmox"),
                    "https://github.com" + dl: MANIFEST_V393.encode()})
        rel = align.fetch_release("v3.93", urlopen=r)
        self.assertEqual((rel.tag, rel.source), ("v3.93", "HamSCI/sigmond-proxmox"))

    def test_web_path_named_tag_present_but_not_latest_refuses(self):
        # Present on sigmond, but without the API nothing proves it is no
        # prerelease: refuse, never fall back.
        r = Router({S_API + "/tags/v3.94": 403,
                    S_WEB + "/latest": (b"<html>", S_WEB + "/tag/v3.95"),
                    S_WEB + "/expanded_assets/v3.94": b"<html>"})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release("v3.94", urlopen=r)
        self.assertNotIsInstance(cm.exception, align.ReleaseNotFound)
        self.assertIn("rate limit", str(cm.exception))
        self.assertFalse([u for u in r.seen if "proxmox" in u])

    def test_sigmond_release_without_sigmond_row_refuses(self):
        no_row = MANIFEST.replace("    sigmond          daba1f6\n", "")
        r = Router({S_API + "/latest": _rel_json("v3.53", "https://dl/s"),
                    "https://dl/s": no_row.encode(),
                    P_API + "/latest": _rel_json("v3.53", "https://dl/s")})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=r)
        self.assertIn("sigmond", str(cm.exception))
        self.assertFalse([u for u in r.seen if "proxmox" in u])

    def test_new_stem_manifest_asset_found(self):
        name = "sigmond-v3.94-20261121-release.manifest.txt"
        m94 = MANIFEST.replace("v3.53", "v3.94")
        # API path
        r = Router({S_API + "/latest": _rel_json("v3.94", "https://dl/s", name=name),
                    "https://dl/s": m94.encode()})
        self.assertEqual(align.fetch_release(urlopen=r).tag, "v3.94")
        # web path
        dl = f"/HamSCI/sigmond/releases/download/v3.94/{name}"
        r = Router({S_API + "/latest": 403,
                    S_WEB + "/latest": (b"<html>", S_WEB + "/tag/v3.94"),
                    S_WEB + "/expanded_assets/v3.94": _assets_html(("v3.94", name)),
                    "https://github.com" + dl: m94.encode()})
        rel = align.fetch_release(urlopen=r)
        self.assertEqual((rel.tag, rel.source), ("v3.94", "HamSCI/sigmond"))

    def test_manifest_href_re_is_per_slug(self):
        page = _assets_html(("v3.93", "x.manifest.txt"), slug="HamSCI/sigmond-proxmox").decode()
        self.assertEqual(align.manifest_href_re("HamSCI/sigmond").findall(page), [])
        self.assertEqual(len(align.manifest_href_re("HamSCI/sigmond-proxmox").findall(page)), 1)

    def test_release_source_defaults_to_proxmox(self):
        rel = align.Release(tag="v3.93", manifest_text="", appliance_commit=None, components={})
        self.assertEqual(rel.source, "HamSCI/sigmond-proxmox")

    def test_image_file_drift_falls_back_on_404(self):
        self.assertEqual(align.RAW_BASES, (
            "https://raw.githubusercontent.com/HamSCI/sigmond-proxmox",
            "https://raw.githubusercontent.com/HamSCI/sigmond-appliance"))
        self.assertEqual(align.RAW_BASE, align.RAW_BASES[0])
        good = b"#!/bin/bash\nnew\n"
        r = Router({f"{align.RAW_BASES[0]}/v3.53/sigmond-location-check": 404,
                    f"{align.RAW_BASES[1]}/v3.53/sigmond-location-check": good})
        got = align.image_file_drift("v3.53", read_local=lambda p: good, urlopen=r)
        self.assertEqual([d["status"] for d in got], ["current"])

    def test_image_file_drift_does_not_fall_back_on_5xx(self):
        r = Router({f"{align.RAW_BASES[0]}/v3.53/sigmond-location-check": 503,
                    f"{align.RAW_BASES[1]}/v3.53/sigmond-location-check": b"#!/bin/bash\n"})
        got = align.image_file_drift("v3.53", read_local=lambda p: b"x", urlopen=r)
        self.assertEqual([d["status"] for d in got], ["unknown"])
        self.assertEqual(len(r.seen), 1)

    def test_web_path_latest_asset_page_404_does_not_fall_back(self):
        # /latest named v3.94 on sigmond; a 404 on its asset page is a
        # broken release, not an absent one.
        r = Router({S_API + "/latest": 403,
                    S_WEB + "/latest": (b"<html>", S_WEB + "/tag/v3.94"),
                    S_WEB + "/expanded_assets/v3.94": 404,
                    P_API + "/latest": _rel_json("v3.93", "https://dl/p")})
        with self.assertRaises(align.LookupError_) as cm:
            align.fetch_release(urlopen=r)
        self.assertNotIsInstance(cm.exception, align.ReleaseNotFound)
        self.assertFalse([u for u in r.seen if "proxmox" in u])
