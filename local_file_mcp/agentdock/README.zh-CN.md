# AgentDock 和 Secure MCP Tunnel

[English](README.md)

本目录是 Windows 本地文件服务的可选隧道入口。普通桌面 MCP 客户端可直接通过 stdio 连接。隧道模式下，客户端连接本机 AgentDock 的 `127.0.0.1:18765/mcp`，AgentDock 通过带认证头的 HTTP 请求访问 `127.0.0.1:18181/mcp`。

## 准备程序

从你有使用权的发行渠道取得所需可执行文件。仓库保留第三方许可和组件清单。首次运行前请核对供应方公布的版本、签名或散列。

- 将兼容的 `agentdock.exe` 放在此目录的 `bin/` 下。它需要支持动态 MCP 工具、`streamable_http` 和注册表的 `header_env`。已有兼容的 Go 源码时，可以运行 `.\build.ps1 -Source <源码目录>`。也可将用户环境变量 `AGENTDOCK_BINARY` 指向该程序。计划任务需要能读取同一个变量。
- 将 Secure MCP Tunnel 的 Windows 客户端 `tunnel-client.exe` 和发行版要求的配套程序放在 `../tools/tunnel-client/`，或让当前用户的 `PATH` 能找到客户端。自带 `cloudflared.exe` 的发行版请保持其文件布局。
- 准备自己的 Tunnel ID 和对应的 Runtime API key。主机绑定文件、凭据和账号记录均由本机生成。

## 首次配置

以下命令从仓库的 `local_file_mcp` 目录运行。先按说明安装 Python 环境。隧道使用固定的回环端口、当前 Windows 用户的漫游 profile 和 Windows 计划任务名，同一台机器建议使用一个活动安装。在已有部署的电脑上，使用隔离的 Windows 环境验证另一份安装。[Local File MCP 安装指南](../../README.zh-CN.md)

```powershell
.\agentdock\configure.ps1 -EnrollHost -SkipHealthCheck
.\setup_profile.ps1
.\mcpctl.cmd save-key
.\mcpctl.cmd install
.\mcpctl.cmd up
.\mcpctl.cmd status
```

`setup_profile.ps1` 提示输入 Tunnel ID，也接受 `-TunnelId`。它根据公开模板生成项目内的本地主 profile 参考文件，在 `%APPDATA%\tunnel-client` 生成活动 profile 和安装目录标记。凭据经 `save-key` 保存在当前 Windows 用户的 DPAPI 存储中。使用仓库根目录的多账号入口可以添加或暂停额外账号。

`-EnrollHost` 首次把实际 Windows 主机名记录到 `agentdock/runtime/pinned-host.txt`。后续启动和看护会校验主机名、回环地址及唯一上游。迁移到另一台电脑时，从干净源码重新登记。工作目录和生成的注册表位于 `agentdock/runtime/`，任务和检查日志留在本机。

```powershell
.\agentdock\verify.ps1
.\mcpctl.cmd stop
```

`verify.ps1` 需要已经启动的本机服务。它验证动态工具发现和调用，并将含本机运行信息的结果保存在被忽略的 `reports/` 下。停用隧道后，如需注销这份安装的计划任务，运行 `.\mcpctl.cmd uninstall`。标准 stdio 安装无需执行隧道配置。
