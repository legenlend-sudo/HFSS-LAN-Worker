# HFSS LAN Worker 通用发行版 1.1.0

Windows x64 上的 HFSS 局域网直连 worker 离线安装包。解压后一键安装，即可让一台新的
Windows 主机成为与现有 worker 对等的受控计算节点（并发受控、磁盘有保护、临时文件自动清扫、版本统一可升级）。

- 协议：`hfss-worker/1`（完全向后兼容既有桥端 `bridge_v2`）
- 运行时：便携 Python 3.14.4 + Caddy 2.11.7（随全量包提供，无需联网）
- 执行器：`hfss_direct_worker`（HTTPS/HTTP 服务）+ `hfss_executor`（并发/磁盘门禁、隔离临时目录与自动回收）
- 适用：Windows 10/11 x64、已安装 Ansys Electronics Desktop（2020 R2–2025 R2 任一版本）
- 版本：见 `VERSION`

## 1. 前置条件

1. 目标机已安装 AEDT，且能正常启动、能拿到许可证；
2. 目标机与桥机网络互通（局域网或 Tailscale 均可）；
3. 用将来跑 HFSS 的**普通 Windows 桌面账户**解压和运行（不要直接在管理员窗口或 SYSTEM 账户下装）；
4. 解压到**本机 NTFS 目录**，不要在网络盘、U 盘或压缩包里直接运行；
5. 确保所在磁盘留有充足可用空间（默认低于 `20 GB` 拒绝接新单，低于 `50 GB` 在 `/v1/health` 预警）。

## 2. 一键离线安装（推荐，1.1.0 新增）

在普通用户下直接双击 **`Install-Worker.cmd`**，或在普通 PowerShell 执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-Worker.ps1
```

可选：在同一 U 盘或解压目录放一份团队预设文件 `fleet-defaults.json`（如预填 `bridge_ip`、`max_concurrent_jobs`、`min_free_gb`），安装脚本会自动读取。

`Install-Worker.ps1` 会自动完成：
1. `Unblock-File` 解除离线 zip 锁定；
2. 校验 `SHA256SUMS.txt`；
3. 自动探测 IPv4（优先 Tailscale）与已安装最高版本 AEDT，写入 `config\deployment.json`；
4. 初始化私有 ACL、生成本机独立 token、生成 `worker.json` 与 `Caddyfile`；
5. **仅弹一次 UAC** 配置桥机白名单防火墙与 `Install-AedtTemp.ps1`（将 AEDT 全局临时目录收拢至 `state\aedt_temp`）；
6. 启动 worker 并安装登录自启 + 5 分钟崩溃看门狗；
7. 执行 `04-Test.ps1` 完整性门禁（含磁盘与并发门禁检查）并导出 `bridge-connection\`。

最后把 **`bridge-connection\` 目录**拷回桥机（不要拷 `state\caddy\`），在桥端执行 `register` / `probe`。

> 如需分步手动安装，仍保留 `00-Setup.ps1` → `Verify-Package.ps1` → `01-Configure.ps1` →（管理员）`02-Enable-Firewall.ps1` & `Install-AedtTemp.ps1` → `03-Start.ps1` → `07-Install-Logon-Task.ps1` → `04-Test.ps1` → `05-Export-Connection.ps1`。

## 3. 原地升级与版本统一（1.1.0 新增）

升级时**自动保留** `config\deployment.json`、`state\`（含 token、CA 私钥、在途任务、日志）和 `bridge-connection\`，无需重新导出连接包或重配防火墙；升级前会自动等待活跃任务排空并备份旧代码，若升级后 `04-Test.ps1` 失败自动回滚。

- **离线机升级（推荐拷几十 KB 的 `*-code.zip`）**：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\Upgrade-Worker.ps1 -Package .\HFSS-LAN-Worker-1.1.0-code.zip
  ```
- **联网机从 GitHub Releases 升级**：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\Upgrade-Worker.ps1 -FromGitHub -Repo <owner>/<repo>
  ```
- **打包发布新版本**（重算 `SHA256SUMS.txt`，在 `dist\` 同时生成全量包、轻量代码升级包与 `release-manifest.json`）：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\Build-Release.ps1
  ```

## 4. 关键保护机制与配置项（`config\deployment.json`）

| 配置项 | 默认值 | 说明 |
|---|---:|---|
| `max_concurrent_jobs` | `1` | 硬并发上限。超限时返回 `HTTP 503` + `code=worker_busy` + `Retry-After: 30`（桥端调度器会温和退避重试，不误判为 `input_rejected`） |
| `warn_free_gb` | `50` | 低于此剩余空间时，`/v1/health` 状态进入 `warn` 并附带 `warnings` |
| `min_free_gb` | `20` | 接单前检查剩余空间；不足时先自动触发一次临时文件与过期作业回收，仍不足返回 `HTTP 507 Insufficient Storage`（`code=disk_low`） |
| `emergency_free_gb` | `5` | 紧急低盘阈值；维护线程与接单前均开启激进清扫，且超过 10 分钟未 ack 的终态作业优先回收以防写死状态文件 |
| `unacked_ttl_hours` | `48` | 桥端长期未 ack 的终态作业兜底回收时长，防止 `jobs\` 永久堆积 |
| `max_records` | `2000` | `records\` 与 `index.json` 自动滚动裁剪上限 |
| `aedt_temp_dir` | `""` | 默认指向 `state\aedt_temp`。每个作业自动隔离至 `job_<job_id>` 并注入 `TEMP`/`TMP`/`HFSS_WORKER_TEMP_DIR`/`ANSYS_TEMP_DIR`，退出即删；后台维护每 30 秒按 **PID 存活检测**清理 `hfss_*_<pid>.pjt`（活进程永不误删，死进程立即回收） |

其他自动保护：
- **日志有界轮转**：`launcher.py` 对 `worker`/`caddy` 的 stdout/stderr 内置 10 MB × 3 份轮转；`launcher` 自身日志超 5 MB 自动轮转；
- **丰富遥测**：`GET /v1/health` 与 `09-Status.ps1` 实时上报 `version`、`status`、`accepting_jobs`、`capacity`、`disk`、`storage`、`warnings`；
- **远程/手工即时清扫**：支持 `POST /v1/maintenance/cleanup`（或运行已升级为 PID 感知的 `Clean-WorkerTemp.ps1`）。

## 5. 随时关闭、调参、零残留卸载（1.1.0 新增）

- **随时停用并释放内存/暂存（防止 5 分钟看门狗自动拉起）**：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\Disable-Worker.ps1
  ```
  会自动禁用计划任务、优雅停止 worker/caddy、核验残留进程为 0，并立刻清扫临时目录；随时用 `.\Enable-Worker.ps1` 一键恢复。
- **在线调参（不重置 token/CA）**：
  ```powershell
  .\Set-WorkerConfig.ps1 -Show
  .\Set-WorkerConfig.ps1 -MaxConcurrentJobs 2 -MinFreeGb 30 -WarnFreeGb 60
  ```
- **彻底卸载（零内存/零磁盘/零系统钩子残留）**：
  双击 **`Uninstall-Worker.cmd`**，或在 PowerShell 运行：
  ```powershell
  .\Uninstall-Worker.ps1                # 清空自启任务、防火墙、AEDT default.cfg 复原、state/logs/config/temp（保留干净安装包）
  .\Uninstall-Worker.ps1 -PurgeBundle   # 同上，退出后连整个 HFSS-LAN-Worker 目录一并彻底删除
  ```

## 6. 目录说明

| 目录/文件 | 说明 |
|---|---|
| `Install-Worker.cmd` / `.ps1` | 一键离线安装入口 |
| `Disable-Worker.ps1` / `Enable-Worker.ps1` | 彻底停用（含禁用看门狗并清临时盘）/ 重新启用 |
| `Set-WorkerConfig.ps1` | 查看与修改并发、磁盘阈值、TTL、AEDT 等运行参数 |
| `Uninstall-Worker.cmd` / `.ps1` | 零残留卸载（删任务、删防火墙、复原 AEDT cfg、删状态与目录） |
| `Upgrade-Worker.ps1` | 离线/GitHub 原地升级（保凭据、排空、失败自动回滚） |
| `Build-Release.ps1` | 重算校验和并生成全量包 + 代码升级包 + 清单 |
| `runtime\python` / `bin\caddy` | 便携 Python 3.14.4 与 Caddy 2.11.7，勿改 |
| `hfss_direct_worker` / `hfss_executor` | worker 核心代码 |
| `tests\test_worker_v110.py` | 零依赖内置回归测试（`runtime\python\python.exe -B -m unittest discover -s tests`） |
| `config\deployment.json` | 本机配置（Setup 生成，含 IP/版本/并发/磁盘阈值） |
| `state\` | token、CA、任务、日志、`aedt_temp`；**私有 ACL，不要外传** |
| `bridge-connection\` | 05 导出给桥机的连接资料 |

## 7. 版本历史

- **1.1.0**（2026-12-16）：面向多机长期运行的稳定性与运维大改。
  - 新增硬并发上限 `max_concurrent_jobs`（超限返 `503 worker_busy` 兼容桥端退避重试）；
  - 新增三级磁盘空间护栏（`warn/min_accept/emergency` + `HTTP 507` + 接单前自救清理 + `DiskFullError` 精准识别）；
  - 扩容 `/v1/health` 与 `09-Status.ps1`（版本号、活跃并发、磁盘余量、未 ack 积压与清扫统计），新增 `POST /v1/maintenance/cleanup`；
  - 落地每作业独立隔离临时目录 + 后台维护线程按 PID 存活精准清扫 `hfss_*_<pid>.pjt`（同步升级 `Clean-WorkerTemp.ps1`）；
  - 新增未 ack 终态作业兜底 TTL、`records/` 滚动裁剪与 10 MB × 3 日志自动轮转；
  - 新增 `Install-Worker.cmd/.ps1`、`Upgrade-Worker.ps1`（离线 zip + GitHub Release）、`Build-Release.ps1` 与内置回归测试 `tests\test_worker_v110.py`。
- **1.0.1**（2026-11-25）：部署完整性门禁（`04`）、缺自启告警（`03`）、导出预检（`05`）、5 分钟崩溃看门狗（`07`）、进程存活校验（`09`）。
- **1.0.0**（2026-11-24）：首个通用发行版。
