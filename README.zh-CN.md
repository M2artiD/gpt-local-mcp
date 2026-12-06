# Local File MCP

[English](README.md)

在 Windows 上通过 MCP 客户端读写一个指定的工作区。默认入口通过标准输入输出（stdio）运行，支持目录浏览、文本搜索、创建、精确编辑、复制和移动。修改已有文件前会在工作区的 `.local-mcp-backups/` 内保留备份。

## 安装并连接桌面客户端

准备 Python 3.10 或更高版本，在仓库根目录打开 PowerShell，运行以下命令。如果执行策略阻止脚本，可以先审阅源码，再在当前窗口运行 `Set-ExecutionPolicy -Scope Process RemoteSigned`。

```powershell
cd .\local_file_mcp
.\install_windows.ps1
```

如果机器上有多个 Python，可给安装脚本传入 `-PythonExe` 和选定的解释器路径。安装会创建项目内的 `.venv`、用户目录下的 `Documents\AI-Workspace`，并在当前目录生成两份 UTF-8 配置片段。安装路径会写入片段，移动项目后请重新生成。

| 客户端 | 安装脚本生成的文件 | 配置方式 |
| --- | --- | --- |
| Claude Desktop / Cursor | `mcp-config-for-claude-cursor.json` | 将其中的 `local_file_mcp` 条目并入客户端配置的 `mcpServers`。 |
| VS Code | `mcp-config-for-vscode.json` | 将其中的 `local_file_mcp` 条目并入工作区 `.vscode/mcp.json` 的 `servers`。 |

重新加载客户端，调用 `workspace_info` 核对工作区，再用 `create_file` 创建一个测试文本，用 `read_file` 读回。更换工作区时，在客户端实际使用的配置中将 `env.LOCAL_MCP_ROOT` 改为专用目录的绝对路径，重启该 MCP 连接。默认文件服务接收相对于工作区的路径。

## 扩展入口与权限

默认安装启动 `server.py`。需要多工作区、软删除、后台作业或 SSH 时，可在客户端配置的 `args` 中将入口改为同目录的 `server_plus.py`。同样可以通过 stdio 使用它。需要远程接入的 Windows 用户可另行配置 AgentDock 和隧道。[隧道配置与停用步骤](local_file_mcp/agentdock/README.zh-CN.md)

扩展入口的本地配置文件放在 `local_file_mcp/` 下。各项配置由运行服务的账户管理。

| 配置 | 用途 |
| --- | --- |
| `roots.txt` | 每行填写 `别名=目录绝对路径`。例如 `docs=D:\McpWorkspace`。未提供此文件时可使用客户端的 `LOCAL_MCP_ROOT`。 |
| `access-policy.json` | 默认关闭本机命令与隧道管理。将 `local_commands` 显式设为 `restricted` 或 `unrestricted` 后，本机命令和后台作业才可执行。 |
| `ssh-hosts.txt` | 每行填写一个允许访问的 SSH 别名。默认列表为空。使用已配置别名和非交互 SSH 身份。 |
| `tunnel_management` | `access-policy.json` 中的布尔字段。设为 `true` 后，连接方可查询隧道账号、读取服务诊断和请求重启。 |

扩展入口可以在确认后永久清空它自己的回收区。文件访问范围与命令权限独立。即使使用 `restricted`，命令仍在当前 Windows 账户下执行，该模式只额外过滤部分危险命令。启用 SSH 后，远程命令也具有对应远程账户的权限。需要隔离时，请使用权限受限的系统账户，并把要共享的文件放在专用目录里。工作区、备份、日志和个人配置已加入仓库根目录的忽略规则。

## 本地验证

从 `local_file_mcp/` 运行以下命令。协议测试使用临时工作区和本地服务，账号测试使用合成数据。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe scripts\verify_stdio_hardening.py
.\.venv\Scripts\python.exe scripts\verify_http_concurrency.py
.\.venv\Scripts\python.exe scripts\final_checks.py
powershell.exe -NoProfile -File .\tests\test_tunnel_accounts.ps1
powershell.exe -NoProfile -File .\tests\test_tunnel_peers.ps1
```

GitHub Actions 会在推送和 PR 时于 Windows 上用 Python 3.10 和 3.13 运行测试。CI 通过 stdio 启动默认入口 `server.py`，验证工具发现和工作区读取。它也检查扩展入口的文件工具和重连，Python 单测覆盖 Windows 后台作业启动。上面的本地 stdio 命令还会检查重连后的作业连续性。

仓库协作者可以发起 PR。访客可以在 Issues 中报告问题或提出建议。

本项目 Python 依赖固定使用 MCP SDK 2.3.0。Windows 隧道另需用户安装兼容的 AgentDock、隧道客户端，并持有自己的隧道凭据。接入实际服务后的验证步骤见隧道文档。

## 许可

项目许可见根目录的 LICENSE。隧道客户端目录保留供应方的许可、声明与组件清单，相关二进制由使用者单独取得。[项目许可](LICENSE) · [第三方许可和声明](local_file_mcp/tools/tunnel-client/NOTICE)
