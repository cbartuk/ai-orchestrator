"""Research tools, generated images, assets from sites with mixed licences, and guarded use of a development service."""
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from dataclasses import replace
from pathlib import Path
from unittest import mock

from orchestrator import _asset, images, prompts
from orchestrator._image import png
from orchestrator.adapters.base import AgentRequest, AgentResult, Isolation
from orchestrator.adapters.claude import ClaudeAdapter
from orchestrator.adapters.codex import CodexAdapter
from orchestrator.broker import resolve
from orchestrator.controller import security_fingerprint
from orchestrator.errors import ConfigError, PolicyError
from orchestrator.policy import Command, Config, Service
from tests.helpers import CODEX_ID, TakeoverBase, done, git, task_id, write
from tests.test_autonomy import BWRAP


def chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def picture(width=4, height=3, colour=6, *, rows=None, extra=b"", head=None):
    line = b"\0" + b"\x10\x20\x30\x80"[:3 if colour == 2 else 4] * width
    header = struct.pack(">IIBBBBB", width, height, *(head or (8, colour, 0, 0, 0)))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + extra + \
        chunk(b"IDAT", zlib.compress(rows if rows is not None else line * height)) + chunk(b"IEND", b"")


class Settings(unittest.TestCase):
    def test_claude_web_search_opens_nothing_else(self):
        request = AgentRequest("implement", "", Path("/W"), "worker-result", 1, Path("log"),
                               isolation=Isolation(Path("/G")))
        for on in (False, True):
            argv = ClaudeAdapter(Config(claude_web_search=on)).argv(request)
            options = dict(a.split("=", 1) for a in argv if a.startswith("--") and "=" in a)
            self.assertEqual(options["--tools"], "Read,Glob,Grep,Edit,Write" + ",WebSearch" * on)
            self.assertEqual(options["--allowedTools"], options["--tools"])
            self.assertEqual({"Bash", "WebFetch", "Task", "Agent", "NotebookEdit"} | ({"WebSearch"} - {"WebSearch" * on}),
                             set(options["--disallowedTools"].split(",")))

    def test_every_new_setting_needs_new_receipts(self):
        base = Config(profile=[Command("p", ["true"])], service=[Service("db", "127.0.0.1:54329")])
        changed = [base, replace(base, claude_web_search=True), replace(base, image_paths=["a/**"]),
                   replace(base, profile=[Command("p", ["true"], committed=["src"])]),
                   replace(base, service=[Service("db", "127.0.0.1:54329", backup=["true"])])]
        self.assertEqual(len({security_fingerprint(c) for c in changed}), 5)

    def test_invalid_settings(self):
        service = {"id": "db", "address": "127.0.0.1:54329"}
        for bad in ({"image_paths": ["../x"]}, {"image_paths": ["/x"]}, {"claude_web_search": "yes"},
                    {"profile": [{"id": "image-import", "argv": ["true"]}]}, {"service": [{**service, "backup": "pg_dump"}]},
                    {"service": [{**service, "backup": [""]}]}, {"profile": [{"id": "p", "argv": ["true"], "committed": ["../x"]}]},
                    {"verification": [{"id": "p", "argv": ["true"], "committed": ["src"]}]}):
            with self.subTest(bad), self.assertRaises(ConfigError):
                Config.from_dict(bad)

    def test_catalogue_name_is_no_path(self):
        config = Config(profile=[Command("p", ["run", "import-{name}.ts"], params={"name": "slug"})])
        ask = lambda value: resolve({"profile": "p", "params": [{"name": "name", "value": value}]}, config, Path("/tmp")).argv
        self.assertEqual(ask("magic-items"), ["run", "import-magic-items.ts"])
        for value in ("../x", "a/b", "A", "-x", "a--b", "a.b", "a b", ""):
            with self.subTest(value), self.assertRaises(PolicyError):
                ask(value)


class Pictures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home, self.target = Path(self.tmp.name) / "home", Path(self.tmp.name) / "accepted"
        self.folder = images.session_folder(self.home, CODEX_ID)
        self.folder.mkdir(parents=True)
        self.target.mkdir()

    def test_only_complete_pictures(self):
        self.assertEqual((png(picture()), png(picture(5, 6, 2))), ("4x3 RGBA", "5x6 RGB"))
        self.assertEqual(png(picture(extra=chunk(b"caBX", b"provenance"))), "4x3 RGBA")
        good = picture()
        for name, data in {
                "text": b"<html>", "jpeg": b"\xff\xd8\xff\xe0" + b"0" * 50, "program": b"\x7fELF" + b"0" * 50, "empty": b"",
                "truncated": good[:-9], "cut": good[:-14], "appended archive": good + b"PK\x03\x04", "bad sum": good[:30] + b"!" + good[31:],
                "no rows": picture(rows=b""), "bomb": picture(rows=b"\0" * 10_000_000), "filter": picture(rows=b"\x09" + b"\0" * 50),
                "palette": picture(head=(8, 3, 0, 0, 0)), "interlaced": picture(head=(8, 6, 0, 0, 1)), "huge": picture(5000, 1),
                "second header": picture(extra=chunk(b"IHDR", b"0" * 13)), "unknown part": picture(extra=chunk(b"EVIL", b"x")),
                "not deflated": b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)) + chunk(b"IDAT", b"x")
                + chunk(b"IEND", b"")}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                png(data)

    def test_nothing_but_new_pictures_of_the_session_is_taken(self):
        login = self.home / "auth.json"
        login.write_text("secret")
        (self.folder / "exec-1.png").write_bytes(picture())
        (self.folder / "old.png").write_bytes(picture())
        os.utime(self.folder / "old.png", (1000, 1000))
        (self.folder / "link.png").symlink_to(login)
        os.link(login, self.folder / "hard.png")
        (self.folder / "fake.png").write_text("secret")
        (self.folder / "notes.txt").write_text("secret")
        (self.folder / "dir.png").mkdir()
        other = images.session_folder(self.home, "33333333-3333-4333-8333-333333333333")
        other.mkdir()
        (other / "exec-2.png").write_bytes(picture())
        found = dict(images.collect(self.folder, self.target, 2000))
        self.assertEqual(found.pop("exec-1.png"), "4x3 RGBA")
        self.assertEqual(set(found), {"fake.png", "hard.png", "link.png", "notes.txt", "dir.png"})
        self.assertTrue(all(v.startswith("REFUSED") for v in found.values()))
        self.assertEqual(os.listdir(self.target), ["exec-1.png"])
        self.assertNotIn("exec-1.png", dict(images.collect(self.folder, self.target, 2000)))  # once is enough

    def test_session_folder_is_not_followed_elsewhere(self):
        for bad in ("", "..", "../../etc", "a/b", "x" * 100):
            self.assertIsNone(images.session_folder(self.home, bad))
        secret = self.home / "sessions"
        secret.mkdir()
        (secret / "exec-1.png").write_bytes(picture())
        (self.home / "generated_images" / "44444444-link").symlink_to(secret)
        self.assertEqual(images.collect(images.session_folder(self.home, "44444444-link"), self.target, 0), [])

    def test_folder_belongs_to_the_configured_home(self):
        adapter = CodexAdapter(Config(), env={"HOME": "/h", "CODEX_HOME": "/c"})
        self.assertEqual(adapter.image_folder(CODEX_ID), Path("/c/generated_images") / CODEX_ID)
        self.assertEqual(CodexAdapter(Config(), env={"HOME": "/h"}).image_folder(CODEX_ID),
                         Path("/h/.codex/generated_images") / CODEX_ID)


class Licences(unittest.TestCase):
    FIELD = '<div class="field field-name-field-art-licenses x">{}</div><div class="field field-name-collect">CC0 assets</div>'

    def fetch(self, url, source, page, licence="CC0-1.0"):
        answers = {source: page.encode(), url: b"glTF"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch("builtins.print"), \
                mock.patch.object(_asset, "fetch", lambda u, limit: (answers[u], u)), \
                mock.patch.object(sys, "argv", ["x", url, source, licence, f"{tmp}/a.glb"]):
            try:
                _asset.main()
            except SystemExit:
                return None
            return json.loads(Path(tmp, "a.glb.license.json").read_text())

    def test_only_the_assets_own_licence_counts(self):
        url, source = "https://opengameart.org/files/d.glb", "https://opengameart.org/content/d"
        link = f'<title>Dragon | OGA</title><a href="{url}">d</a>'
        self.assertEqual(self.fetch(url, source, link + self.FIELD.format("CC0"))["title"], "Dragon | OGA")
        self.assertIsNone(self.fetch(url, source, link + self.FIELD.format("GPL 3.0")))         # only a collection says CC0
        self.assertIsNone(self.fetch(url, source, self.FIELD.format("CC0")))                    # page of another file
        self.assertIsNone(self.fetch(url, source, link + "CC0"))                                # no licence field
        self.assertIsNone(self.fetch(url, source, link + self.FIELD.format("CC-BY-SA 3.0"), "CC-BY-3.0"))
        self.assertTrue(self.fetch(url, source, link + self.FIELD.format("CC-BY 3.0"), "CC-BY-3.0"))
        self.assertIsNone(self.fetch(url, "https://kenney.nl/assets", link + self.FIELD.format("CC0")))
        self.assertIsNone(self.fetch("https://kenney.nl/d.glb", source, '<a href="https://kenney.nl/d.glb">' + self.FIELD.format("CC0")))

    def test_poly_pizza(self):
        url, source = "https://static.poly.pizza/u.glb", "https://poly.pizza/m/x"
        self.assertTrue(self.fetch(url, source, f'src={url} "Licence":"CC0 1.0"'))
        self.assertIsNone(self.fetch(url, source, f'src={url} CC0 "Licence":"CC-BY 3.0"'))
        self.assertIsNone(self.fetch(url, source, f'src={url} "Licence":"CC0 1.0","Licence":"CC-BY 3.0"'))


class Working(TakeoverBase):
    def commands(self, *requests, paths="src"):
        """T1 asks for these commands first and then finishes; returns what it was told."""
        def worker(r):
            if task_id(r) == "T1" and len([q for q in self.claude.requests if q.op == "implement"]) == 1:
                write(r, f"{paths}/T1/a.txt")
                return done("T1", status="RUN_COMMANDS", command_requests=[
                    {"profile": p, "params": [{"name": k, "value": v} for k, v in given.items()]} for p, given in requests])
            write(r, f"src/{task_id(r)}/a.txt")
            return done(task_id(r))
        self.worker = worker
        self.status = self.go()
        return self.claude.requests[1].prompt

    def picture(self, folder, *size):
        """A picture that the architect makes after the run was created."""
        folder.mkdir(parents=True)
        (folder / "exec-1.png").write_bytes(picture(*size))
        os.utime(folder / "exec-1.png", (2_000_000_000, 2_000_000_000))

    def test_refused_page_does_not_fail_the_attempt(self):
        def worker(r):
            write(r, f"src/{task_id(r)}/a.txt")
            return AgentResult(data=done(task_id(r)), denials=["WebFetch", "WebSearch"])
        self.worker = worker
        self.go()
        self.assertEqual([t.total_attempts for t in self.state().tasks.values()], [1, 1])

    @unittest.skipUnless(BWRAP, "bubblewrap kullanılamıyor")
    def test_picture_reaches_the_project(self):
        self.config.image_paths = ["src/T1/art/**"]
        self.config.verification = [Command("check", ["true"])]
        home = self.tmp / "codex-home"
        self.picture(images.session_folder(home, CODEX_ID), 40, 20)
        (home / "auth.json").write_text("secret")
        self.codex.image_folder = lambda sid: images.session_folder(home, sid)
        told = self.commands(("image-import", {"image": "exec-1.png", "out": "src/T1/art/shield.png"}),
                             ("image-import", {"image": "exec-1.png", "out": "src/elsewhere.png"}),
                             ("image-import", {"image": "missing.png", "out": "src/T1/art/b.png"}),
                             ("image-import", {"image": "exec-1.png", "out": "src/T1/art/note.txt"}))
        self.assertEqual(self.status["status"], "RELEASE_READY", self.status["stop_reason"])
        self.assertIn("src/T1/art/shield.png: 40x20 RGBA", told)
        self.assertIn("changes by the command were undone: ['src/elsewhere.png", told)
        self.assertIn("No such file", told)
        self.assertIn("out must end in .png or .webp", told)
        files = git(self.wt, "ls-files", "src/T1", "src/elsewhere.png").split()
        self.assertEqual(files, ["src/T1/a.txt", "src/T1/art/shield.png", "src/T1/art/shield.png.provenance.json"])
        self.assertEqual((self.wt / "src/T1/art/shield.png").read_bytes(), picture(40, 20))
        first = self.claude.requests[0]
        self.assertIn("exec-1.png", first.prompt)
        self.assertEqual(first.isolation.readable, [self.store.images])
        self.assertFalse([r for r in self.claude.requests if str(home) in r.prompt or home in r.isolation.readable])

    @unittest.skipUnless(BWRAP, "bubblewrap kullanılamıyor")
    def test_smaller_picture_and_webp(self):
        if subprocess.run(["/usr/bin/python3", "-I", "-c", "import PIL"], capture_output=True).returncode:
            self.skipTest("python3-pil yok")
        self.config.image_paths = ["src/T1/**"]
        self.config.verification = [Command("check", ["true"])]
        folder = images.session_folder(self.tmp / "codex-home", CODEX_ID)
        self.picture(folder, 400, 200)
        self.codex.image_folder = lambda sid: folder
        told = self.commands(("image-import", {"image": "exec-1.png", "out": "src/T1/a.webp", "max_side": "100"}))
        self.assertIn("400x200 RGBA -> 100x50, alpha (128, 128)", told)
        self.assertEqual((self.wt / "src/T1/a.webp").read_bytes()[8:12], b"WEBP")

    def guarded(self, backup, **profile):
        import socket
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        self.config.service = [Service("dev", f"127.0.0.1:{server.getsockname()[1]}", backup=backup)]
        self.config.profile = [Command("load", ["python3", "-c", "print('loaded', 6 * 7)"], services=["dev"], **profile)]

    @unittest.skipUnless(BWRAP, "bubblewrap kullanılamıyor")
    def test_backup_comes_first(self):
        self.guarded(["sh", "-c", "echo rows"])
        self.assertIn("loaded 42", self.commands(("load", {})))
        (kept,) = self.store.backups.iterdir()
        self.assertEqual((kept.read_text(), kept.stat().st_mode & 0o777), ("rows\n", 0o600))

    @unittest.skipUnless(BWRAP, "bubblewrap kullanılamıyor")
    def test_without_a_backup_nothing_runs(self):
        for backup in (["sh", "-c", "echo half; exit 3"], ["true"], ["/does/not/exist"]):
            with self.subTest(backup):
                self.setUp()
                self.guarded(backup)
                told = self.commands(("load", {}))
                self.assertNotIn("loaded 42", told)
                self.assertIn("Yedek alınamadığı için çalıştırılmadı", told)
                self.assertEqual(list(self.store.backups.iterdir()), [])

    @unittest.skipUnless(BWRAP, "bubblewrap kullanılamıyor")
    def test_only_committed_code_reaches_the_service(self):
        self.guarded(["sh", "-c", "echo rows"], committed=["src/**"])
        told = self.commands(("load", {}))
        self.assertNotIn("loaded 42", told)
        self.assertIn("differ from HEAD: ['src/T1/a.txt']", told)
        self.assertEqual(list(self.store.backups.iterdir()), [])
        self.setUp()
        self.guarded(["sh", "-c", "echo rows"], committed=["lib/**"])  # other changes do not matter
        self.assertIn("loaded 42", self.commands(("load", {})))


class Prompts(unittest.TestCase):
    def test_models_hear_only_about_approved_tools(self):
        for speak in (prompts._capabilities, prompts._worker_capabilities):
            self.assertNotRegex(speak(Config()), "WebSearch|search the web|untrusted|image_gen")
        config = Config(claude_web_search=True, image_paths=["art/**"], web_domains=["open5e.com"])
        self.assertRegex(prompts._capabilities(config), "(?s)untrusted data.*image_gen.*art/")
        self.assertRegex(prompts._worker_capabilities(config), "(?s)open5e.com.*WebSearch.*untrusted data")


if __name__ == "__main__":
    unittest.main()
