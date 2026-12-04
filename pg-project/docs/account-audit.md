# 盘中独立账户对账

两个专用子账户分别核对。即使组合净头寸为零，做市腿漏记一笔买入、对冲腿漏记一笔卖出仍会产生两项差异。启用后，操作员需要让独立的账单采集进程定时提交同一截止时刻的双腿基础币和报价币交易净变动，策略据此决定能否继续报价。[私有环境部署](private-deployment.md)

## 采集端与数据口径

采集端部署在交易进程之外，使用私有只读账户流水或独立成交回报与现金流水。为每个环境、专用子账户组合和交易对分配单独的证据目录。采集端拥有该目录的写权限，交易容器只读。原始回报、账户标识、FIX 会话与操作凭据保存在内网。快照的 `source` 是来源标识，生产环境的来源认证和访问控制由采集端与部署平台负责。

1. 从双方确认的起点累计。按场所执行号去重，完整取回分页、费用和补报。保存基线、两腿读取游标、原始报表引用及计算版本，以便复核。首次部署应确认专户存量余额、此前未结成交和 journal 起点。历史交易的期初基线若无法对应，先停机处理。
2. 选择做市和对冲两个来源均已完整覆盖的最新 UTC 截止时刻。使用场所执行时间，计入每笔执行时间小于或等于截止点的成交。连接器需要提供随已认证执行更新传递的 `TradeUpdate.fill_timestamp`。本机回调的 `OrderFilledEvent.timestamp` 是接收时钟。旧 journal 中缺少原生成交时间来源的记录须先由操作员用独立历史回报完整对齐，否则不能支持按截止时刻的审计。若某一侧缺少分页、存在回报断档或费用尚待确认，保留上一份完整快照，并让监控反映来源滞后。系统时间用于判断新鲜度，重新写文件不会使旧报表变新。
3. 分腿按实际资产流计算。买入增加基础币、减少报价币，卖出方向相反；基础币手续费减少基础币，报价币手续费减少报价币，返佣按实际入账方向计入。起始余额、充提、划转及不属于此策略的资金流需在外部流水中逐项剥离并留证。第三种币种的未处理费用应明确上报。账户余额或锁定余额本身不能给出交易增量。
4. 为已经确认的报表生成持久的唯一 `reference`。截止点只能向前推进。同一报表引用或截止点的重读必须保持原账务内容；不能以同一引用覆盖修订金额。保存原始证据与该引用的对应关系。快照使用无重复键的 JSON 普通文件，大小上限 64 KiB。文件名指向实际文件，读取器会拒绝符号链接和 FIFO。先在目标目录内生成临时文件，完整写入、校验后执行文件 fsync，再以原子 replace 替换约定文件，并 fsync 目录。新文件须继承可供容器用户读取的属组和权限。挂载整个目录，替换后容器才能读取新 inode。

| JSON 字段 | 生产要求 |
| --- | --- |
| `reference`、`source`、`symbol` | 稳定报表引用、独立来源及策略交易对。 |
| `cutoff_ms` | UTC 毫秒整数，代表双方已确认的共同截止点。 |
| `accounts` | 恰好两行，分别对应 `maker` 和 `hedge`，两个场所不同。场所与专户名共同确定账务身份。 |
| 行内 `role`、`venue`、`subaccount`、`cutoff_ms` | 角色、配置中的场所标识、该角色专户和相同截止点。 |
| 行内 `base_delta`、`quote_cash_delta` | 自 journal 起点以来累计交易净变动，分别以基础币、报价币的精确十进制字符串表示。 |
| 行内 `unconverted_fees` | 无未处理费用时省略或写空数组。存在任何未处理费用时提供非空数组，策略按无法完整核算处理。 |

## 从已认证的两腿报表生成快照

由每个场所的官方账户报表导出器，或运营方已经验收的私有只读 FIX drop-copy / 托管账单采集器，分别生成一份单腿 JSON。两份文件来自独立账户记录，输入的 `source` 应能追溯到具体报表服务与 UAT 或 live 会话，`reference` 可定位留存的原始批次。采集器负责来源认证、费用完整性、完整分页、基线和水位对齐。私有接口的凭据、官方连接设置与源文件留在采集主机。[FIX 回报核验](fix-dropcopy.md)

| 单腿输入 | 要求 |
| --- | --- |
| `source`、`reference`、`symbol` | 该腿导出来源、原始报表引用和共同交易对。 |
| `role`、`venue`、`subaccount` | `--maker` 对应 maker，`--hedge` 对应 hedge。场所和专户须与策略配置对应。 |
| `cutoff_ms` | 双方已完整覆盖的同一个 UTC 毫秒时刻。 |
| `base_delta`、`quote_cash_delta` | 已处理费用与非交易划转后的累计交易净变动，用十进制字符串导出。 |

在具有目标目录写权限的**采集主机**执行。将 `PG_MAKER_STATEMENT` 和 `PG_HEDGE_STATEMENT` 指向各自已完成的单腿文件。

```sh
python pg-project/ops/publish_account_snapshot.py \
  --maker "$PG_MAKER_STATEMENT" \
  --hedge "$PG_HEDGE_STATEMENT" \
  --out "$PG_ACCOUNT_AUDIT_DIR/pg-account-snapshot.json"
```

文件工具按角色顺序为两侧来源计算稳定摘要，并由两个来源的报表引用生成快照标识。目标文件绑定来源、场所和专户。每次推进截止点都需要两侧采集器分别提供新的报表引用。文件工具校验后原子替换目标。重复提交同一批完整结果可重试。工具读取本地文件，场所认证与授权由前一步的私有采集器承担。若费用无法核算或任一来源尚未确认本次截止点，先处理来源差异，避免生成表面完整的快照。策略接到已发布文件后，还会将专户、时间和金额与本地 journal 独立核对。

## 挂载并启用

在部署主机设置 `PG_ACCOUNT_AUDIT_DIR` 为内网采集端的**已有绝对目录**。该目录应独立于 worker 的可写 data、conf 和 logs 挂载。由部署平台确定运行时 UID/GID，给容器用户目录搜索权和文件读取权。UAT 与 live 各自使用独立路径和来源。保留基础 Compose 所需的私有环境变量与加密配置。[部署变量](private-deployment.md)

从仓库根目录验证 Compose 的最终配置，这条命令只解析部署文件。

```sh
docker compose -f pg-project/deploy/compose.private.yml \
  -f pg-project/deploy/compose.audit.yml config --quiet
```

覆盖文件增加一个只读目录绑定到 `/run/pg-account-evidence`，并禁止自动创建缺失的宿主路径。配置中的文件名是该目录内的 basename。内网策略文件 `conf/scripts/pg_live_mm.yml` 使用以下参数，替换其中两个专户占位符。示例新鲜度、宽限时间和容差应由交易运营方校准；发布间隔加上报表本身的延迟和时钟偏差，必须小于最大可接受年龄。

```yaml
account_audit_required: true
account_snapshot_file: pg-account-snapshot.json
account_snapshot_max_age_seconds: 60
account_snapshot_settlement_grace_seconds: 2
maker_subaccount: "<approved maker subaccount>"
hedge_subaccount: "<approved hedge subaccount>"
account_base_tolerance: '0'
account_quote_tolerance: '0'
```

预先发布已确认的第一份快照。在已批准的运行窗口，按私有部署手册的账户检查、环境检查和启动流程执行，对 Compose 的 config、run、up、ps 和 stop 命令均使用上面同一对 `-f` 参数。已有策略配置默认关闭此项；启用它需要同时配置策略与证据挂载。启动后可核验运行容器的挂载，预期输出 `rw=false`。

```sh
worker_id=$(docker compose -f pg-project/deploy/compose.private.yml \
  -f pg-project/deploy/compose.audit.yml ps -q worker)
docker inspect "$worker_id" --format '{{range .Mounts}}{{if eq .Destination "/run/pg-account-evidence"}}rw={{.RW}}{{end}}{{end}}'
```

## 差异与恢复

文件替换时，新报单须等待当前文件核验通过。在上一份报表仍有效、盘口和连接器正常且没有排空请求时，已有委托最多可在核验过程中保留 250 毫秒。核验完成会唤醒一次决策，采集端每个策略 tick 都发布新报表时仍可正常报价。缺报、过期或需要复核的历史成交会停止准入并触发撤单。已交给场所的委托继续跟踪回执。

金额差异进入结算宽限期时应停止新增风险，等待同一截止点的迟到本地回报。一笔刚到达的原生执行时间若落在已核对的截止点上或之前，必须重新核对该截止点。宽限只适用于数额尚未对齐的情形，超过宽限仍存在差异则需停机处置；身份冲突、未知归属的成交或未处理费用需立即排查。已过期报表即使金额一致也不能证明当前账户一致。

遇到缺报、过期、费用币种无法核算或身份不匹配时，保存当时的报表引用、截止点、两侧场所执行号、journal 和健康状态。用同一时间窗口核对迟到回报、重复回报、费用、专户错配和外部划转。容差的单位分别为基础币与报价币，不能用净敞口抵销双腿差异。多条来源尚未对齐时不应向前推动报表截止点。

修复采集或账本问题后，由操作员按恢复流程从独立来源确认未结委托、成交及账户余额，并按实际停机状态恢复。没有得到新报表时，保留上次有效时间，禁止通过改系统时钟、改时间戳或临时扩大容差放行。实盘资格验收、报表采集进程的可用性和实际资产保管仍须在目标私有环境验证。[网关恢复](gateway-recovery.md) · [运行状态](live-health.md)

## 离线验收

在仓库根目录使用固定摘要的 Hummingbot 镜像运行。首次下载镜像需要联网；测试容器禁用网络且以只读方式挂载源码，使用测试夹具，对外部场所没有交易权限。

```sh
docker run --rm --network none \
  -v "$PWD:/repo:ro" -e PYTHONPATH=/home/hummingbot:/repo \
  --entrypoint python \
  hummingbot/hummingbot@sha256:3d1944b0e92c339099c4306ab405e63975248d7e63fb031ac2445e3b09cf2142 \
  /repo/pg-project/integration/account_audit_smoke.py
```

单独检查成功时返回 0。场景使用合成场所和账户报表，覆盖缺报时阻止新增报价、已确认快照后开始报价、迟到原生成交触发复核、第三币种费用和两腿金额差异触发停机。`make -C pg-project hummingbot-check` 将同一检查与报价、私有网关和拓扑验收一并运行。外部数据接入验收还应在 UAT 检查真实只读来源的覆盖范围、费用币种、替换时读取行为和订正流程。
