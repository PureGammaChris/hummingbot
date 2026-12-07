# 内网运行与版本放行

公开部分只包含原生 Hummingbot 策略、回放、监控和验收工具。内网部分包含场所连接器、FIX 字典、证书、会话号、账户、原始订单及回报。参考做市腿使用 Binance 现货，外部对冲腿使用 KuCoin 现货。两条腿均可使用通过内部审查的现货连接器。报价币和基础资产在两腿须一致。

## UAT 部署

1. 从被测 Git 提交检出完整源码。在 Hummingbot v2.18.0 的固定运行时中安装两条 UAT 腿的内部连接器及所需 FIX 引擎，以公司镜像仓库的 **digest** 标识最终镜像。确认场所标识、原生 post-only 行为、唯一订单标识、执行回报以及撤单最终累计量的查询均可用。[私有连接器契约](private-connector.md)
2. 由内网部署系统设置绝对路径 `PG_PRIVATE_ROOT`，为同一个专用子账户和交易对只分配一个活动实例及一个持久化数据卷。准备其中的 `conf/`、`data/`、`logs/`、`certs/`。Compose 要求代码、策略配置及 journal 目录预先存在；挂载路径写错时会在创建 worker 时失败，以免生成新的空数据目录。重启前仍须核对已存在的目录确实属于该账户，首次部署才使用新建的空 journal 目录。在 Hummingbot 客户端初始化私有配置及两个连接器的加密凭据。把配置密码文件交给部署系统，通过 `PG_HB_PASSWORD_FILE` 指定路径。挂载的 `conf/scripts/pg_live_mm.yml` 在 UAT 使用 [双场所 UAT 样例](../examples/private-uat.yml)。Compose 的 `PG_EXECUTION_ENVIRONMENT` 默认值为 `uat`。部署环境、策略配置和双腿驱动的实际会话环境必须一致。修改连接器、交易对、费用、资金、敞口、亏损和时间限额；UAT 操作员在账户和通路确认后启用该配置。
3. 设置 `PG_HB_IMAGE` 为已检查的私有镜像摘要，配置内网 DNS、VPN、场所 IP 白名单和必要的出口规则。将真实的 UAT 驱动注册名分别设置为 `PG_MAKER_CONNECTOR` 和 `PG_HEDGE_CONNECTOR`。标准 Compose 使用 bridge 网络，无对外监听端口。网络接入由内网平台提供。运行以下命令，前两步只解析部署或检查已安装连接器，最后一步会以真实连接器协议启动订单流。UAT 必须使用场所确认的 UAT 会话、账户与端点。

```sh
docker compose -f pg-project/deploy/compose.private.yml config --quiet
docker compose -f pg-project/deploy/compose.private.yml run --rm --no-deps --entrypoint python worker /pg-ops/connector_preflight.py --uat-pair --maker "$PG_MAKER_CONNECTOR" --hedge "$PG_HEDGE_CONNECTOR"
docker compose -f pg-project/deploy/compose.private.yml up -d worker
docker compose -f pg-project/deploy/compose.private.yml ps
```

UAT 运行时把日志账本、心跳和排空标记放在数据卷的 `pg-uat/` 子目录；实盘沿用原有数据路径。对 UAT 的网络出口只放行测试会话目的地，凭据只在该环境有效。经授权进行小额实盘 canary 时，给独立部署设置 `PG_EXECUTION_ENVIRONMENT=live` 并提供相符的 `execution_environment: live` 配置、专用账户和数据卷。

要验证盘中账户对账，请在内网配置两腿独立账单来源，并在部署命令中同时指定 `compose.audit.yml`。账户对账参与本轮资格验收时，核对实际挂载与 `account_audit_required: true`，并演练断流、账务差异和恢复。[只读证据挂载与发布命令](account-audit.md)

首次启动使用有明确期初资金、没有外部未结委托的专用现货子账户。策略净敞口和损益从该基线计算；期初现货库存的市值不自动作为新增做市收益。禁止日常通过更换作用域或删除账本恢复下单。

每个新部署单独核对图像摘要、私有连接器修订、公开策略提交和脱敏风险配置摘要。内部仓库保留对应部署清单。Compose 的重启策略要求调度方先查看回报与持久化状态，再恢复实例。多节点需由基础设施提供单活租约及失效节点隔离。一个主机的 SQLite 文件锁无法隔离另一台宿主机的私有副本。

## 故障验收和停机

依次观测双腿就绪、盘口新鲜、交易规则有效和额度充足；在场所 UAT 触发部分成交、同一 ExecID 重发、撤单与成交竞态、会话断开重连、报单结果未知、深度耗尽、心跳中断和亏损停机。验收须持有独立于本地账本的订单、逐笔成交、费用和账户变动。未知数量、账目差异、状态冲突应触发停止和对账。FIX 传输序号与业务成交 ID 分开去重。持久化 FIX 序号、重传缓存和会话日切属于私有引擎职责。

计划停机使用 drain 标记，等待做市委托撤销、对冲和成交回报结清，按专用子账户对账，再停止容器。异常断电时由独立监控探针发现过期心跳，由值班人员使用场所侧撤单/风险控制并复核两腿。对于 FIX 4.4，使用独立的 drop-copy 与策略数据库逐单核对。检查覆盖部分成交、重复执行报告、撤单终态、净基础币和计价币费用。真实资产变动还要与独立账单核对。[FIX 对账命令与字段映射](fix-dropcopy.md)

每次切换部署镜像前留存 SQLite 的一致性备份及原始网关流水。回退后使用兼容的账本继续对账，禁止通过回滚账本丢弃已发生的成交。[健康与排空](live-health.md) · [恢复与对账](gateway-recovery.md)

## 发布证据

UAT 通过后，由账户所有者授权在独立小额账户做真实资金 canary，保留原始双腿订单、成交和账户对账证据。本文没有授予任何实际账户额度。获准发布的范围由具体镜像、策略提交、风险政策和私有驱动摘要共同标识。GitHub CI 验证签名、报告完整性和提交绑定；场所原始报告和签发权属于内网验收方。

内网验收服务生成 UTF-8 JSON，字段如下。UTC 时间格式使用 `YYYY-MM-DDTHH:MM:SSZ`，摘要为小写十六进制 SHA-256。

| 字段 | 内容 |
|---|---|
| `schema`, `commit` | 固定 `pg-qualification/v1` 和完整的 40 位策略提交 |
| `connector_sha256`, `deployment_sha256`, `risk_policy_sha256` | 私有驱动、实际部署清单和已审批风险政策的 SHA-256 |
| `uat`, `canary` | 各含 `start`、`end`、`checks`；先 UAT，再经授权 canary |
| `checks` | 场景名到 `{"passed":true,"observations":正整数,"evidence_sha256":"实际证据摘要"}` 的映射 |
| `findings` | 未知订单、重复记账、无法解释的现金或仓位差异、排空后挂单数，均为整数 |
| `issued_at`, `expires_at` | 签发和过期的 UTC 时间；由内网审批方确定有效期 |

必需场景和差异字段由验证器中的 `UAT`、`LIVE` 和 `ZERO_FINDINGS` 定义。每个场景须关联可在内网取回的证据和负责人。验收服务在受控签名机对报告原始字节执行 Ed25519 签名。示例中的文件名指内网生成的实际材料。

```sh
openssl pkeyutl -sign -rawin -inkey qualification-private.pem -in evidence.json -out evidence.sig
python pg-project/ops/verify_qualification.py --commit "$(git rev-parse HEAD)" \
  --evidence evidence.json --signature evidence.sig --public-key qualification-public.pem
```

GitHub 管理员需配置受保护环境 `pg-commercial-qualification` 的批准人、main 分支限制、签名机构公钥变量 `PG_QUALIFICATION_PUBLIC_KEY_B64` 和两份环境密文 `PG_QUALIFICATION_EVIDENCE_B64`、`PG_QUALIFICATION_SIGNATURE_B64`。三者都是对应文件原始字节的 Base64。环境中的部署标识还须与已签报告匹配，变量名称及审查规则见[交付手册](operations.md)。签名私钥不进入 GitHub。CI 验证不等价于审计原始交易证据；签发方需要独立核查。只有指定提交完成以上步骤且人工触发发布流程后才创建 PG 的版本、标签与分发包。
