# M3b 可选 Python 夹具

2026-12-09 已在 Docker Desktop 上核验 Pydantic 的固定类型转换夹具。开发样本 `pydantic/pydantic#12673` 的初始正文明确报告 2.12.4，创建时刻为 2026-01-06 21:22:05 UTC。按这一时刻解析五个依赖，逐个核对 PyPI wheel 的上传时间和 SHA-256。在锁定的 Python 3.12.8 镜像中离线安装，实际运行返回 `validated integer 2.12.4`，退出码为 0。这个结果验证了环境和固定断言，原 Issue 的故障是否复现仍未知。 [镜像、依赖及实测记录](m3b-verification.json)

模块默认独立于分诊循环。运行入口接收仓库、Issue 时间和固定夹具标识。缺少唯一且可核验的软件版本时跳过。镜像、依赖锁、Issue 时刻或策略文件的哈希变化后，需要重新验收。

| 容器验收 | 实测 |
| --- | --- |
| 网络、文件系统与权限 | 仅有回环接口，根文件系统只读，无宿主挂载，UID 65532，移除全部 Linux capabilities，禁止获取新权限 |
| CPU 和内存 | 常规夹具上限为 1 核、2 GiB。用 48 MiB 测试容器确认达到内存上限时由内核终止 |
| 进程数 | 常规上限 32。另用上限为 4 的测试容器确认有限次创建子进程会被拒绝 |
| 超时 | 休眠测试超过 1 秒即中止并删除容器。正式夹具的墙钟上限为 60 秒 |

以下命令需要 Docker、Python 3.12 和 `uv`，镜像准备阶段可以读取 PyPI。沙箱内只运行项目维护的具名 Python 片段。

```bash
python scripts/m3b_sandbox.py prepare --m1-dir .local/m1 --fixture-dir .local/m3b/case12673 --issue 'pydantic/pydantic#12673'
python scripts/m3b_sandbox.py verify --fixture-dir .local/m3b/case12673
python scripts/m3b_sandbox.py run --m1-dir .local/m1 --fixture-dir .local/m3b/case12673 --issue 'pydantic/pydantic#12673'
```
