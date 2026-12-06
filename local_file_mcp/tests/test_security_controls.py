import asyncio
import hashlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server_plus
from mcp_http_auth import LocalMcpAuth
from mcp_runtime import CORE_SOURCE_FILES, source_digest


class SecurityControls(unittest.TestCase):
    def test_http_auth_rejects_missing_and_accepts_bearer(self):
        seen = []

        async def app(scope, receive, send):
            seen.append(scope)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        guarded = LocalMcpAuth(app, token="t" * 40)

        async def invoke(headers):
            sent = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                sent.append(message)

            await guarded({"type": "http", "path": "/mcp", "headers": headers}, receive, send)
            return sent

        missing = asyncio.run(invoke([]))
        self.assertEqual(missing[0]["status"], 401)
        accepted = asyncio.run(invoke([(b"authorization", b"Bearer " + (b"t" * 40))]))
        self.assertEqual(accepted[0]["status"], 200)
        self.assertEqual(len(seen), 1)

    def test_health_path_bypasses_auth(self):
        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        guarded = LocalMcpAuth(app, token="t" * 40)

        async def invoke():
            sent = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                sent.append(message)

            await guarded({"type": "http", "path": "/healthz", "headers": []}, receive, send)
            return sent

        self.assertEqual(asyncio.run(invoke())[0]["status"], 200)

    def test_query_token_and_conflicting_headers_are_rejected(self):
        seen = []

        async def app(scope, receive, send):
            seen.append(scope)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        guarded = LocalMcpAuth(app, token="t" * 40)

        async def invoke(headers, query_string=b""):
            sent = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                sent.append(message)

            await guarded(
                {"type": "http", "path": "/mcp", "query_string": query_string, "headers": headers},
                receive,
                send,
            )
            return sent

        query = asyncio.run(invoke([], b"local_mcp_token=" + (b"t" * 40)))
        self.assertEqual(query[0]["status"], 401)
        conflict = asyncio.run(
            invoke(
                [
                    (b"x-local-mcp-token", b"t" * 40),
                    (b"authorization", b"Bearer " + (b"x" * 40)),
                ]
            )
        )
        self.assertEqual(conflict[0]["status"], 401)
        malformed = asyncio.run(
            invoke(
                [
                    (b"x-local-mcp-token", b"t" * 40),
                    (b"authorization", b"Basic " + (b"t" * 40)),
                ]
            )
        )
        self.assertEqual(malformed[0]["status"], 401)
        self.assertEqual(len(seen), 0)

    def test_file_tools_cannot_mutate_control_plane(self):
        with tempfile.TemporaryDirectory() as raw:
            config = Path(raw)
            control = config / "access-policy.json"
            control.write_text("{}", encoding="utf-8")
            with patch.object(server_plus, "CONFIG_DIR", config), patch.object(
                server_plus, "_is_protected", return_value=False
            ):
                with self.assertRaisesRegex(ValueError, "控制面保护"):
                    server_plus._assert_writable(control, "编辑")

    def test_hardlink_alias_cannot_mutate_control_plane(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "root"
            root.mkdir()
            control = Path(raw) / "server_plus.py"
            control.write_text("control", encoding="utf-8")
            alias = root / "alias.py"
            try:
                os.link(control, alias)
            except (OSError, NotImplementedError):
                self.skipTest("hard links unavailable")
            with patch.object(server_plus, "CONFIG_DIR", Path(raw)), patch.object(
                server_plus, "_is_protected", return_value=False
            ):
                with self.assertRaisesRegex(ValueError, "控制面保护"):
                    server_plus._assert_writable(alias, "编辑")

    def test_symlink_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            target = base / "target"
            target.mkdir()
            link = base / "link"
            try:
                link.symlink_to(target, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("directory symlinks unavailable")
            (base / "roots.txt").write_text(f"main={link}\n", encoding="utf-8")
            with patch.object(server_plus, "CONFIG_DIR", base):
                with self.assertRaisesRegex(ValueError, "符号链接"):
                    server_plus._roots()

    def test_source_digest_changes_when_core_source_changes(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            project = Path(server_plus.__file__).resolve().parent
            for name in CORE_SOURCE_FILES:
                shutil.copy2(project / name, root / name)
            original = source_digest(root)
            target = root / "mcp_http_auth.py"
            target.write_text(target.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
            self.assertNotEqual(original, source_digest(root))

    def test_source_digest_covers_http_entry_and_safety_modules(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            project = Path(server_plus.__file__).resolve().parent
            for name in CORE_SOURCE_FILES:
                shutil.copy2(project / name, root / name)
            original = source_digest(root)
            target = root / "mcp_http_server.py"
            target.write_text(target.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
            self.assertNotEqual(original, source_digest(root))
            target.write_text((project / "mcp_http_server.py").read_text(encoding="utf-8"), encoding="utf-8")
            target = root / "mcp_http_safety.py"
            target.write_text(target.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
            self.assertNotEqual(original, source_digest(root))


if __name__ == "__main__":
    unittest.main()
