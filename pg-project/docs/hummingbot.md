# Hummingbot 纸面交易适配器

`scripts/pg_paper_mm.py` 使用 Hummingbot v2.18.0 的 `StrategyV2Base`、`OrderCandidate`、`BudgetChecker` 和现货纸面撮合器。PG 的 AS 定价、库存倾斜、阶梯数量与盘口校验来自 `pgmm.quotes`。适配器每个 tick 读取总 ETH 库存与本地订单簿，对照在途委托。报价相同时保留排队位置，超额敞口或过期行情会触发撤单。首次观测必须等订单簿序号再前进一次才会报价。新鲜度使用本地观测序号推进的时间，无法测量交易所到本机的单向延迟。

参考模板与接口均来自 Hummingbot v2.18.0，提交号为 `3351adad0a09f6a57a202219d3e52fe794672421`，上游采用 Apache License 2.0。[SimplePMM 模板](https://github.com/hummingbot/hummingbot/blob/3351adad0a09f6a57a202219d3e52fe794672421/scripts/simple_pmm.py) · [Strategy V2 基类](https://github.com/hummingbot/hummingbot/blob/3351adad0a09f6a57a202219d3e52fe794672421/hummingbot/strategy/strategy_v2_base.py) · [上游许可证](https://github.com/hummingbot/hummingbot/blob/3351adad0a09f6a57a202219d3e52fe794672421/LICENSE)

## 在官方镜像离线验收

在仓库根目录运行以下命令。首次下载官方镜像需要数 GB 磁盘空间。验收容器禁用网络，使用 Hummingbot 的 Cython 测试纸面交易所、回测时钟、订单跟踪器与预算检查器。测试覆盖创建双边限价单、保留同价委托、行情停滞撤单、库存上限停止新增买单，配置拒绝真实交易连接器，以及实际纸面成交回调入账、手续费、重复回执和异常回执停报。

```bash
docker run --rm --network none \
  -v "$PWD:/repo:ro" -e PYTHONPATH=/home/hummingbot:/repo \
  --entrypoint python \
  hummingbot/hummingbot@sha256:3d1944b0e92c339099c4306ab405e63975248d7e63fb031ac2445e3b09cf2142 \
  /repo/pg-project/integration/hummingbot_smoke.py
```

## 在 Hummingbot 客户端接入公开行情

使用已经初始化的 Hummingbot v2.18.0 客户端。在仓库根目录执行安装命令，将 `HB_ROOT` 设为 Hummingbot 源码检出或官方 Docker Compose 的项目目录。

```bash
cp scripts/pg_paper_mm.py "$HB_ROOT/scripts/"
cp conf/scripts/pg_paper_mm.yml "$HB_ROOT/conf/scripts/"
```

源码安装使用相同的 Hummingbot Python 环境执行 `python -m pip install --no-deps ./pg-project`。使用官方 Compose 时，保留上游已有的卷，再将本仓库的 `pgmm` 目录只读挂载到 `/home/hummingbot/pgmm`，并把上游服务的镜像设为上文验收的摘要。重新创建服务使挂载生效。

在 Hummingbot 交互终端设置纸面余额并启动，`status` 可查看挂单，`history` 查看成交，`stop` 停止策略。

```text
balance paper ETH 1
balance paper USDT 10000
start --v2 pg_paper_mm.yml
status
```

样例以 1 ETH 为目标，允许偏离 0.5 ETH。盘口源为 Binance 公开现货行情，余额、订单与成交均由 Hummingbot 本地模拟。限价单提交前再次检查价格是否穿过对手方，纸面撮合器仅提供普通 LIMIT 语义。外部市场对冲策略与多场所执行演示使用仓库独立回放入口。

## 成交账本与运行监控

每次启动会在 Hummingbot 的 `data/` 目录创建独立的 `pg-paper-<运行编号>.sqlite3`。在客户端运行 `status` 可查看完整路径和回执错误。Hummingbot 的 MarketsRecorder 也保留原始交易记录。对账以本次启动的纸面余额为期初值。

适配器按订单 ID 与成交 ID 去重，在收到回执时保存盘口中价，将 ETH 手续费按成交价折算为 USDT，并以实际净 ETH 变化入账。对于重复回执沿用原中价。无法确认手续费币种、成交标识、中价、重复事件一致性或账本写入时，本次运行停止报价，并在下一 tick 撤销剩余委托。用 MarketsRecorder 和纸面余额核对错误记录后再启动新一轮。

在可读取数据库的目录中，将 `PG_DB` 设为该次运行的实际文件，使用实时评估价查询已提交的损益。以下示例用 2,000 USDT 估值。

```bash
python -m pgmm.monitor --db "$PG_DB" --symbol ETH-USDT --mark 2000
```
