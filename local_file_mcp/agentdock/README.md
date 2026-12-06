# AgentDock and Secure MCP Tunnel

[简体中文](README.zh-CN.md)

AgentDock is part of the optional Secure MCP Tunnel setup for Local File MCP on Windows. Desktop MCP clients can connect directly over stdio. When you use a tunnel, the local tunnel client forwards requests to AgentDock at `http://127.0.0.1:18765/mcp`. AgentDock sends authenticated HTTP requests to the local MCP server at `http://127.0.0.1:18181/mcp`.

## Prerequisites

Obtain the required executables from a distribution you are authorized to use. Check the publisher's version, signature, or checksum information before running them. This repository includes third-party license notices and a component inventory.

- Place a compatible `agentdock.exe` in this directory's `bin/` folder. The build must support dynamic MCP tools, `streamable_http` transport, and the registry's `header_env` setting. If you have compatible Go sources, run `.\build.ps1 -Source <source-directory>`. You can also point the user environment variable `AGENTDOCK_BINARY` to the executable. The scheduled tasks need access to the same variable.
- Put the Windows Secure MCP Tunnel client `tunnel-client.exe` and its required companion files in `../tools/tunnel-client/`, or make the client available on the current user's `PATH`. Keep the distribution's directory layout intact if it includes `cloudflared.exe`.
- Have your own Tunnel ID and matching runtime API key ready. The setup generates host binding, credential, and account files locally.

## Set up the tunnel

Install Python and the project dependencies first. Then run these commands from the repository's `local_file_mcp` directory. The tunnel uses fixed loopback ports, the current Windows user's roaming profile, and fixed Windows scheduled task names. Run one active installation per machine. If the machine already runs a deployment, use an isolated Windows environment to verify another installation. [Local File MCP installation guide](../../README.md)

```powershell
.\agentdock\configure.ps1 -EnrollHost -SkipHealthCheck
.\setup_profile.ps1
.\mcpctl.cmd save-key
.\mcpctl.cmd install
.\mcpctl.cmd up
.\mcpctl.cmd status
```

`setup_profile.ps1` prompts for your Tunnel ID or accepts it through `-TunnelId`. It uses the public template to generate a local reference profile in the project and writes an active profile and an installation-directory marker to `%APPDATA%\tunnel-client`. The `save-key` command stores the credential using Windows DPAPI for the current user. Use the multi-account launcher at the repository root to add or pause additional accounts.

On first enrollment, `-EnrollHost` records the Windows hostname in `agentdock/runtime/pinned-host.txt`. Later starts and watchdog checks validate the hostname, loopback address, and single upstream. When moving to a different computer, enroll again from a clean copy of the source. The working directory and generated registry files live in `agentdock/runtime/`. Scheduled tasks and diagnostic logs stay on the host.

## Verify or stop the tunnel

```powershell
.\agentdock\verify.ps1
.\mcpctl.cmd stop
```

Run `verify.ps1` while the local service is running to check dynamic tool discovery and calls. Its report contains local runtime details and is placed in the Git-ignored `reports/` directory. After stopping the tunnel, use `.\mcpctl.cmd uninstall` to unregister this installation's scheduled tasks. Standard stdio installations skip tunnel setup.
