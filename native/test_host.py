"""Tests for the native host. Run: native/.venv/bin/python -I -m unittest discover -s native"""

import importlib.util
import json
import struct
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOST = Path(__file__).resolve().parent / "host.py"
spec = importlib.util.spec_from_file_location("host", HOST)
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)


def good_params(**overrides):
    params = {
        "model": "claude-opus-5-5",
        "max_tokens": 16000,
        "betas": ["server-side-fallback-2026-07-01"],
        "fallbacks": "default",
        "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": {"type": "object"}}},
        "system": "rules",
        "messages": [{"role": "user", "content": "data"}],
    }
    params.update(overrides)
    return params


class ValidatedParams(unittest.TestCase):
    def test_accepts_extension_request(self):
        self.assertEqual(host.validated_params(good_params())["model"], "claude-opus-5-5")

    def test_rejects_tools_and_other_fields(self):
        for field in ["tools", "tool_choice", "mcp_servers", "container", "metadata", "stream"]:
            with self.subTest(field=field), self.assertRaises(host.InvalidRequest):
                host.validated_params(good_params(**{field: [{"type": "web_fetch_20260209", "name": "web_fetch"}]}))

    def test_rejects_bad_values(self):
        bad = [
            {"model": "gpt-5"},
            {"model": "claude-opus-5-5/../../v1/files"},
            {"max_tokens": 128000},
            {"max_tokens": "16000"},
            {"max_tokens": True},
            {"messages": []},
            {"messages": [{"role": "assistant", "content": "x"}]},
            {"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "url", "url": "https://x"}}]}]},
            {"messages": [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}]},
            {"betas": ["code-execution-2025-08-25"]},
            {"fallbacks": [{"model": "claude-opus-4-8"}]},
            {"output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": {}}, "task_budget": {}}},
            {"output_config": {"effort": "huge", "format": {"type": "json_schema", "schema": {}}}},
            {"system": "x" * 200_001},
        ]
        for override in bad:
            with self.subTest(override=list(override)), self.assertRaises(host.InvalidRequest):
                host.validated_params(good_params(**override))

    def test_environment_cannot_redirect(self):
        self.assertFalse(any(name.startswith("ANTHROPIC_") for name in host.os.environ))


class UpToDate(unittest.TestCase):
    def test_installed_packages_match_the_pins(self):
        self.assertEqual(host.outdated_packages(), [])

    def test_mismatched_package_is_outdated(self):
        original = host.importlib.metadata.version
        host.importlib.metadata.version = lambda name: "0.0.0" if name == "anthropic" else original(name)
        try:
            self.assertEqual(host.outdated_packages(), ["anthropic"])
            with self.assertRaises(host.Outdated):
                host.check_up_to_date({"type": "ping"})
        finally:
            host.importlib.metadata.version = original


class Framing(unittest.TestCase):
    def run_host(self, message):
        data = json.dumps(message).encode()
        result = subprocess.run(
            [sys.executable, "-I", str(HOST)],
            input=struct.pack("=I", len(data)) + data,
            capture_output=True,
            timeout=30,
        )
        (length,) = struct.unpack("=I", result.stdout[:4])
        return json.loads(result.stdout[4 : 4 + length])

    def test_unknown_type(self):
        self.assertEqual(
            self.run_host({"type": "exfiltrate"}),
            {"ok": False, "error": {"message": "Unknown request type."}, "hostVersion": host.HOST_VERSION},
        )

    def test_newer_extension_is_told_to_update_before_any_api_call(self):
        reply = self.run_host({"type": "messages", "params": good_params(), "minHostVersion": host.HOST_VERSION + 1})
        self.assertEqual(reply["hostVersion"], host.HOST_VERSION)
        self.assertFalse(reply["ok"])
        self.assertTrue(reply["error"]["outdated"])
        self.assertIn("python3 native/install.py", reply["error"]["message"])

    def test_rejects_bad_min_host_version(self):
        reply = self.run_host({"type": "ping", "minHostVersion": "1"})
        self.assertEqual(reply["error"], {"message": "Invalid minHostVersion."})

    def test_invalid_request_is_rejected_before_reading_the_key(self):
        reply = self.run_host({"type": "messages", "params": good_params(tools=[])})
        self.assertFalse(reply["ok"])
        self.assertIn("Unexpected request fields: tools", reply["error"]["message"])


def good_note(**overrides):
    note = {
        "owner": "whatwg",
        "repo": "html",
        "number": 123,
        "extVersion": "0.5.0",
        "mode": "generate",
        "model": "claude-opus-5-5",
        "effort": "medium",
        "private": False,
        "suggested": {"title": "Fix the thing", "body": "Fixes #1."},
        "merged": {"title": "Fix the other thing", "body": "Fixes #1."},
    }
    note.update(overrides)
    return note


class ImproveNotes(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        self.config = root / "config" / "skill-improvement"
        self.notes = root / "state" / "skill-improvement" / host.NOTES_FILE
        self.env = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
        os.environ["XDG_CONFIG_HOME"] = str(root / "config")
        os.environ["XDG_STATE_HOME"] = str(root / "state")
        self.config.mkdir(parents=True)
        self.original_read_api_key = host.read_api_key
        host.read_api_key = lambda: self.fail("read the API key")

    def tearDown(self):
        host.read_api_key = self.original_read_api_key
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.dir.cleanup()

    def opt(self, file, *names):
        (self.config / file).write_text("".join(f"{n}\n" for n in names))

    def test_off_by_default(self):
        self.assertEqual(host.handle({"type": "improveStatus"}), {"ok": True, "enabled": False})
        self.assertEqual(host.handle({"type": "noteMerge", "note": good_note()}), {"ok": True, "written": False})
        self.assertFalse(self.notes.exists())

    def test_opt_out_wins(self):
        self.opt("opt-in", host.SKILL_ID)
        self.opt("opt-out", host.SKILL_ID)
        self.assertFalse(host.handle({"type": "improveStatus"})["enabled"])
        host.handle({"type": "noteMerge", "note": good_note()})
        self.assertFalse(self.notes.exists())

    def test_other_names_dont_opt_in(self):
        self.opt("opt-in", "file-issue", "github-merge-helper", "github-merge-helper-ext", "github.com/someone/github-merge-helper-ext")
        self.assertFalse(host.handle({"type": "improveStatus"})["enabled"])

    def test_writes_and_counts(self):
        self.opt("opt-in", host.SKILL_ID)
        for number in (1, 2):
            self.assertTrue(host.handle({"type": "noteMerge", "note": good_note(number=number)})["written"])
        host.handle({"type": "noteMerge", "note": good_note(owner="Foo", repo="Bar", private=True)})
        status = host.handle({"type": "improveStatus"})
        self.assertEqual(status["counts"], {"whatwg/*": 2, "foo/bar": 1})
        self.assertEqual(status["notesPath"], str(self.notes))
        self.assertEqual(status["checkout"], str(HOST.parent.parent))
        text = self.notes.read_text()
        self.assertIn("## whatwg/* whatwg/html#1 (extension 0.5.0, host 2, ", text)
        self.assertIn("    -Fix the thing\n    +Fix the other thing\n", text)
        self.assertIn("private repository", text)
        self.assertEqual(self.notes.stat().st_mode & 0o777, 0o600)

    def test_quoted_text_cant_add_headings_or_hide_text(self):
        self.opt("opt-in", host.SKILL_ID)
        body = "x\n## whatwg/* whatwg/html#9 (fake\n```\nhi\u202edden\u200b"
        host.handle({"type": "noteMerge", "note": good_note(merged={"title": "T", "body": body})})
        self.assertEqual(host.note_counts(), {"whatwg/*": 1})
        text = self.notes.read_text()
        self.assertIn("    +## whatwg/* whatwg/html#9 (fake", text)
        self.assertIn("+hidden", text)

    def test_size_cap(self):
        self.opt("opt-in", host.SKILL_ID)
        self.notes.parent.mkdir(parents=True)
        self.notes.write_text("x" * host.MAX_NOTES_BYTES)
        self.assertFalse(host.handle({"type": "noteMerge", "note": good_note()})["written"])

    def test_rejects_bad_notes(self):
        self.opt("opt-in", host.SKILL_ID)
        bad = [
            {"owner": "../x"},
            {"repo": ".."},
            {"repo": "html/../../x"},
            {"number": "1"},
            {"number": 0},
            {"extVersion": "1.0\n## x"},
            {"mode": "other"},
            {"model": "gpt-5"},
            {"effort": "huge"},
            {"private": "no"},
            {"suggested": {"title": "x" * 201, "body": ""}},
            {"merged": {"title": "", "body": "x" * 10_001}},
            {"merged": {"title": "", "body": "", "path": "/etc/passwd"}},
            {"path": "/tmp/x"},
        ]
        for override in bad:
            with self.subTest(override=list(override)), self.assertRaises(host.InvalidRequest):
                host.note_merge(good_note(**override))
        self.assertFalse(self.notes.exists())

    def test_group_matches_extension(self):
        self.assertEqual(host.improve_group("WHATWG", "dom"), "whatwg/*")
        self.assertEqual(host.improve_group("web-platform-tests", "wpt"), "web-platform-tests/wpt")


if __name__ == "__main__":
    unittest.main()
