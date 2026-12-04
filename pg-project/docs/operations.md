# 模拟运行与交付手册

## 本地验收

在 `pg-project/` 目录使用 Python 3.11 或更高版本。核心回放只依赖 Python 标准库。

```sh
make check
make wheel
make container-check
make hummingbot-check
```

`make check` 执行单元测试、默认模拟回放和私有网关状态恢复演练。`make wheel` 将可安装的 Python 包写到 `dist/`，首次构建需下载 setuptools。`make container-check` 构建固定基础镜像摘要的 Linux 容器，以 UID 10001 在禁用网络的环境运行同一回放。容器以程序的退出码结束，适合一次性验收或调度任务。直接运行 `python -m pgmm replay --help` 可查当前参数。`make hummingbot-check` 使用固定摘要的 Hummingbot 镜像顺序运行模拟连接器、公开连接器与私有网关实盘适配器的离线请求与回报测试、连接器预检的正常与拒绝路径，首次运行需拉取镜像。Hummingbot 适配器的安装和运行见 [Hummingbot 接入说明](hummingbot.md)。

## 从策略改动到提交

1. 在独立分支记录假设、输入单位、风险限额和可判定的验收条件。例如调整库存倾斜时，记录库存从零转为净多前后的报价中心、报价量与最大敞口。
2. 对受影响的行情、报价、执行、对冲或账本边界增加回归案例。含手续费的成交需要同时验收风险头寸和损益归因。
3. 本地执行 `make check`。按职责拆分提交，标题使用 `feat(quotes): adjust inventory skew` 或 `fix(ledger): reconcile replayed fills` 等形式。避免把密钥、客户数据、真实交易文件写入仓库。
4. 发起 PR，在模板中附验收输入、结果和回退条件。Actions 检查 PR 标题、三个 Python 版本、已安装 wheel 的回放、禁用网络的容器回放和 Hummingbot 模拟交易所集成。建议使用 squash merge，把通过校验的 PR 标题作为合并提交标题。
5. 仓库管理员可在 main 的规则集中将 `Test (Python 3.11)`、`Test (Python 3.12)`、`Test (Python 3.13)`、`Package and replay`、`Hummingbot adapter checks`、`PR title` 设为必需状态，并为发布标签配置写入权限。规则集和合并策略由 GitHub 仓库设置控制。

## 标签与回退

维护者在 main 合入候选代码、审查包版本和 CI 结果。CI 在临时 runner 中构建并测试 wheel。商用资格证据由独立运行环境为确切提交签署，仓库内只维护验证器。维护者完成验收后从 main 手动触发 **PG Qualified Release**。工作流重新运行 PG Verify，核对签名、提交及固定上游祖先，再重新构建、安装并回放该 wheel，同时解开部署归档，检查运行入口、配置和运维工具，重跑全部核心测试与私有网关演练。通过这些步骤后才会创建 `pg-vMAJOR.MINOR.PATCH` 标签和 GitHub Release，包含 wheel、从同一提交导出的完整部署源码归档（包括实盘脚本、配置模板、上游框架及文档）与二者的 SHA256SUMS。工作流还会下载远端草稿资产，核对资产清单、字节校验和、标签目标和签名有效期后才公开 Release。对相同版本和提交的重试同样核对远端资产。

GitHub 仓库管理员需在 Settings → Environments 配置 `pg-commercial-qualification`，限定 main、开启必需的独立审查并防止自行批准。在此环境添加独立签发方公钥的 Base64 值为变量 `PG_QUALIFICATION_PUBLIC_KEY_B64`，将证据 JSON 与独立签名的 Base64 值分别保存为环境 secrets `PG_QUALIFICATION_EVIDENCE_B64`、`PG_QUALIFICATION_SIGNATURE_B64`。签名私钥保留在外部签发系统。发布作业在验签时临时解码这三项，退出该步骤即删除文件；任何缺失或验证失败都会中断发布。通过仓库规则保护 main、资格验证脚本、工作流和 `pg-v*` 标签，限制手动创建或移动标签的权限。

除签名公钥及证据外，维护者应将本次审批的私有连接器、部署清单和风险政策的 SHA-256 分别设为受保护环境变量 `PG_QUALIFIED_CONNECTOR_SHA256`、`PG_QUALIFIED_DEPLOYMENT_SHA256` 与 `PG_QUALIFIED_RISK_POLICY_SHA256`。按实际审批记录填入 64 位小写十六进制值。签名证据中的三个摘要必须与审批值逐项相等。轮换连接器、部署清单或风险政策时，重新执行外部验收并更新对应审批值。内部 UAT、受控实盘及 FIX 成交台账的验收细则见[私有环境部署说明](private-deployment.md)。

下载同一 Release 的 wheel、源码归档和 SHA256SUMS 后，在独立目录执行：

```sh
sha256sum --check SHA256SUMS
python3 -m venv .venv
.venv/bin/python -m pip install --no-index ./*.whl
.venv/bin/python -m pgmm replay
```

若新版本出现异常，停止相应进程，保留输入、版本号、退出码、标准输出和标准错误。重新部署上一个已验收版本；保留其对应的状态备份和原始回放输入。数据库备份使用 SQLite 在线备份接口，或在停止写入并关闭连接后复制数据库。恢复时在副本上核对净持仓、未成交订单、成交唯一键和损益，再恢复任务。

## 值班检查

| 观测 | 操作 |
| --- | --- |
| 行情过期、盘口交叉或序列异常 | 停止新增报价，检查数据源时间及快照序列，重放故障样本。 |
| 剩余净敞口超过预算或长期无法对冲 | 检查外部深度、在途订单和方向性，核对成交回报，记录未覆盖数量。 |
| 账本持仓与独立订单记录不符 | 暂停后续执行，按场所和成交 ID 查重复、漏记、手续费与数量单位。 |
| 容器退出码异常或回放中断 | 保存版本、输入与数据库副本，在隔离目录重现；核对持久化边界后恢复。 |

上线运行需要针对具体账户与交易所验收手续费、限额、撤单确认、断线后的订单查询和成交补录、独立持仓对账及交易权限。模拟回放中的深度、排队和成交是假设，应使用相同窗口的实际观测检验。生产告警接收人和可接受敞口、时延及对账差异阈值由交易运营方设置。
