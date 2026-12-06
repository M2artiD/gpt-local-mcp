# Local File MCP

[简体中文](README.zh-CN.md)

A workspace-scoped [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) filesystem server for Windows. Connect a desktop MCP client over stdio to browse, search, read, create, edit, copy, and move files in a dedicated workspace. The server backs up existing files before editing them.

## Install on Windows

Use Python 3.10 or later. From the repository root, run the installer in PowerShell.

```powershell
cd .\local_file_mcp
.\install_windows.ps1
```

If your execution policy blocks the script, review its source and run `Set-ExecutionPolicy -Scope Process RemoteSigned` in the current PowerShell session. You can pass `-PythonExe` with an interpreter path if several versions of Python are installed.

The installer creates a project-local `.venv` and a workspace at `Documents\AI-Workspace` in your Windows user directory. It generates two UTF-8 configuration snippets with absolute paths. Rerun the installer if you move the repository.

## Connect a desktop client

| Client | Generated file | Where to add the entry |
| --- | --- | --- |
| Claude Desktop or Cursor | `mcp-config-for-claude-cursor.json` | Merge the `local_file_mcp` entry into your client's `mcpServers` configuration. |
| VS Code | `mcp-config-for-vscode.json` | Merge the `local_file_mcp` entry into `servers` in your workspace's `.vscode/mcp.json`. |

Reload the client. Call `workspace_info` to check the exposed directory, then try `create_file` and `read_file` with a test file. The default server uses paths relative to the workspace. To switch directories, set `env.LOCAL_MCP_ROOT` in the client's active configuration and restart the connection. Backups are stored in `.local-mcp-backups/` inside the workspace.

## Optional features and permissions

The installer configures `server.py`. To use multiple roots, a trash directory, background jobs, or SSH, change the script in the client's `args` to `server_plus.py` in the same directory. Both entry points support stdio. Remote access is available through an optional AgentDock and Secure MCP Tunnel setup. [Tunnel setup and shutdown](local_file_mcp/agentdock/README.md)

Manage the expanded server's configuration in `local_file_mcp/` under the Windows account running the service.

| Setting | Behavior |
| --- | --- |
| `roots.txt` | List one `alias=absolute path` per line, for example `docs=D:\McpWorkspace`. Without this file, the server can use `LOCAL_MCP_ROOT` from the client environment. |
| `access-policy.json` | Local commands and tunnel management are disabled by default. To enable local commands and background jobs, set `local_commands` to `restricted` or `unrestricted`. |
| `ssh-hosts.txt` | Add one permitted SSH alias per line. The default list is empty. Hosts need an SSH identity that can authenticate without an interactive prompt. |
| `tunnel_management` | Set this boolean in `access-policy.json` to `true` to let clients view tunnel account status and diagnostics or request a restart. |

Workspace limits apply to file tools. Local commands run with the Windows account's permissions. The `restricted` mode filters some commands. SSH uses the remote account's permissions. Use a dedicated workspace for the files you intend to share and an account with limited system permissions when you need isolation. The expanded server can permanently empty its own trash after explicit confirmation.

## Run the local checks

Run these commands from `local_file_mcp/`. The protocol checks use temporary workspaces and local services. The account tests use synthetic data.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe scripts\verify_stdio_hardening.py
.\.venv\Scripts\python.exe scripts\verify_http_concurrency.py
.\.venv\Scripts\python.exe scripts\final_checks.py
powershell.exe -NoProfile -File .\tests\test_tunnel_accounts.ps1
powershell.exe -NoProfile -File .\tests\test_tunnel_peers.ps1
```

GitHub Actions runs the Windows tests on pushes and pull requests with Python 3.10 and 3.13. CI starts the default `server.py` over stdio to verify tool discovery and workspace reads. It also checks file tools and reconnects with the expanded server, and covers the Windows background job broker in the Python suite. The local stdio command above also checks job continuity across a reconnect.

Repository collaborators can open pull requests. Visitors can use the Issues tab to report bugs or propose changes.

The project pins MCP SDK 2.3.0. Tunnel mode requires compatible AgentDock and tunnel client binaries and your own tunnel credentials. [Tunnel prerequisites](local_file_mcp/agentdock/README.md#prerequisites)

## License

See the root LICENSE file for the project license. The tunnel client directory includes the vendor's license, notices, and component inventory. Obtain the associated binaries separately. [Project license](LICENSE) · [Third-party notices](local_file_mcp/tools/tunnel-client/NOTICE)
