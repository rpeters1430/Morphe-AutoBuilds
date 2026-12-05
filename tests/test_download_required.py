"""Regression tests for downloader.download_required.

curl_cffi responses are not context managers; using `with session.get(...)`
crashed every build in the Dec 5 2026 runs before any APK was downloaded.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import downloader, utils


class _PlainResponse:
    """Mimics curl_cffi's Response: no __enter__/__exit__."""

    def __init__(self, status_code=200, payload=None, exc=None):
        self.status_code = status_code
        self._payload = payload or {}
        self._exc = exc

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        if self._exc:
            raise self._exc
        return self._payload


class DownloadRequiredTests(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        Path("sources").mkdir()
        Path("sources/example.json").write_text(json.dumps([
            {"name": "example"},
            {"provider": "github", "user": "u", "repo": "example-patches", "tag": "latest"},
        ]))
        self.bundle = Path(self._tmp.name) / "patches-1.0.0.mpp"
        self.bundle.touch()
        self.release = {"tag_name": "v1.0.0", "assets": [
            {"name": "patches-1.0.0.mpp", "browser_download_url": "https://x/patches-1.0.0.mpp"},
            {"name": "patches-list.json", "browser_download_url": "https://x/patches-list.json"},
        ]}

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _run(self, response):
        with patch.object(utils, "detect_release", return_value=self.release), \
                patch.object(downloader, "download_resource", return_value=self.bundle), \
                patch.object(downloader.session, "get", return_value=response):
            return downloader.download_required("example")

    def test_requirements_load_from_non_context_manager_response(self):
        files, name = self._run(_PlainResponse(payload={"patches": []}))
        self.assertEqual((files, name), ([self.bundle], "example"))
        self.assertEqual(downloader._release_requirements[self.bundle.resolve()], {"patches": []})

    def test_requirements_failure_never_fails_the_build(self):
        for response in (_PlainResponse(status_code=404),
                         _PlainResponse(status_code=500),
                         _PlainResponse(exc=TypeError("boom"))):
            with self.subTest(status=response.status_code):
                files, _ = self._run(response)
                self.assertEqual(files, [self.bundle])

    def test_bundle_source_uses_non_context_manager_response(self):
        Path("sources/bundle.json").write_text(json.dumps({"bundle_url": "https://x/bundle.json"}))
        with patch.object(downloader.session, "get",
                          return_value=_PlainResponse(payload={"patches": [], "integrations": []})), \
                patch.object(downloader, "download_resource", return_value=self.bundle):
            downloader.download_required("bundle")


if __name__ == "__main__":
    unittest.main()
