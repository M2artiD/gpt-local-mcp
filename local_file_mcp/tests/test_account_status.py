import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import server_plus
from mcp_runtime import CORE_SOURCE_FILES, source_digest


class AccountStatusTests(unittest.TestCase):
    def test_invalid_poll_freshness_env_uses_default(self):
        with patch.dict(os.environ, {"LOCAL_MCP_POLL_FRESHNESS_SECONDS": "invalid"}):
            self.assertEqual(server_plus._poll_freshness_seconds(), 120)

    def test_profile_parser_returns_empty_when_appdata_missing(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(server_plus._tunnel_profile(), ("", "", ""))

    def test_accounts_status_marks_stale_poll_and_never_returns_key(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "access-policy.json").write_text('{"tunnel_management":true}', encoding="utf-8")
            appdata = root / "appdata"
            profile_dir = appdata / "tunnel-client"
            accounts = root / "tunnel-accounts"
            profile_dir.mkdir(parents=True)
            accounts.mkdir()
            project = Path(server_plus.__file__).resolve().parent
            for name in CORE_SOURCE_FILES:
                (root / name).write_bytes((project / name).read_bytes())
            primary = "tunnel_" + "1" * 32
            peer = "tunnel_" + "2" * 32
            peer_two = "tunnel_" + "3" * 32
            (profile_dir / "local-file-mcp.yaml").write_text(
                f'control_plane:\n  tunnel_id: "{primary}"\nhealth:\n  listen_addr: "127.0.0.1:18080"\n',
                encoding="utf-8",
            )
            (accounts / ("credential-" + "a" * 32 + ".json")).write_text(
                json.dumps({"ref": "a" * 32, "name": "Peer", "tunnel": peer,
                            "key": "encrypted-secret", "parallel": True}),
                encoding="utf-8",
            )
            (accounts / ("credential-" + "b" * 32 + ".json")).write_text(
                json.dumps({"ref": "b" * 32, "name": "Peer Two", "tunnel": peer_two,
                            "key": "encrypted-secret", "parallel": True}),
                encoding="utf-8",
            )
            (accounts / ("health-" + "a" * 32 + ".url")).write_text(
                "http://127.0.0.1:18081", encoding="utf-8"
            )
            (accounts / ("health-" + "b" * 32 + ".url")).write_text(
                "http://127.0.0.1:18082", encoding="utf-8"
            )

            def fake_http(url, timeout=4.0):
                if url.endswith("/metrics"):
                    old = time.time() - 300
                    return {"ok": True, "status": 200,
                            "body": f"commands_poll_last_successful_timestamp_seconds {old}"}
                if url.endswith("/api/status"):
                    tunnel = {
                        ":18080": primary,
                        ":18081": peer,
                        ":18082": peer_two,
                    }[next(port for port in (":18080", ":18081", ":18082") if port in url)]
                    return {"ok": True, "status": 200,
                            "body": json.dumps({"control_plane_tunnel_id": tunnel,
                                                "channels": [{"name": "main", "probe_status": "ok"}]})}
                return {"ok": True, "status": 200, "body": "{}"}

            with patch.object(server_plus, "CONFIG_DIR", root), patch.object(server_plus.mcp, "source_digest", source_digest(root)), patch.dict(os.environ, {"APPDATA": str(appdata)}), patch.object(server_plus, "_http_get", side_effect=fake_http):
                result = server_plus.accounts_status()

            self.assertEqual(result["total"], 3)
            self.assertEqual(len(result["accounts"]), 3)
            self.assertEqual({row["state"] for row in result["accounts"]}, {"stale"})
            self.assertTrue(all("key" not in row for row in result["accounts"]))
            self.assertEqual(result["poll_freshness_seconds"], 120)


if __name__ == "__main__":
    unittest.main()
