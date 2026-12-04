# 私有现货做市连接器

公开策略提供双边报价、账户风控和两腿订单日志。私有驱动负责将这些动作映射到实际场所的认证行情、交易会话与执行报告。参考做市腿为 Binance spot，参考对冲腿为 KuCoin spot 主域。两腿须使用同一现货基础币与报价币、各自独立的专用子账户。

## 安装和发现

在内网构建镜像，将经过审查的驱动包放到固定 Hummingbot 发行版的 `/home/hummingbot/hummingbot/connector/exchange/<name>/`。目录含 `__init__.py`、`<name>_utils.py` 和 `<name>_exchange.py`。Hummingbot 通过目录名和 utils 模块构造注册表，再按命名约定导入场所类。采用 `ExchangePyBase`，提供 `KEYS` 配置模型、`DEFAULT_FEES`、`EXAMPLE_PAIR`，并按场所封装认证器、行情跟踪器和私有用户流。将 FIX 引擎及其依赖固化在内网镜像。会话凭据、证书、持久化序号与重传日志由运行环境挂载。[Hummingbot 驱动发现](https://github.com/hummingbot/hummingbot/blob/3351adad0a09f6a57a202219d3e52fe794672421/hummingbot/client/settings.py)

在仓库根目录执行离线检查。将 PG 核心目录挂载到镜像以便预检复用运行时的场所规则。第一条命令在参考镜像内验证两个真实连接器对买卖两个方向构造的请求，并用示例市场元数据检查最小量、名义金额、tick 和 lot 的解析。HTTP 传输使用内存夹具。第二条命令用内网镜像验证私有类可发现及基础方法存在。镜像名称环境变量的值由部署清单提供。

```sh
docker run --rm --network none -v "$PWD/pg-project/ops:/pg-ops:ro" -v "$PWD/pgmm:/home/hummingbot/pgmm:ro" \
  -e PYTHONPATH=/home/hummingbot --entrypoint python \
  hummingbot/hummingbot@sha256:3d1944b0e92c339099c4306ab405e63975248d7e63fb031ac2445e3b09cf2142 \
  /pg-ops/connector_preflight.py --maker binance --hedge kucoin
docker run --rm --network none -v "$PWD/pg-project/ops:/pg-ops:ro" -v "$PWD/pgmm:/home/hummingbot/pgmm:ro" \
  -e PYTHONPATH=/home/hummingbot --entrypoint python \
  "$PG_HB_IMAGE" /pg-ops/connector_preflight.py --discover-only "$PG_MAKER_CONNECTOR"
```

每个私有场所需要在内网版本里添加独立的报单报文夹具、撤单及查单夹具，并对照实际 UAT 回执取得运营验收。默认完整预检对未审查的场所与角色组合返回失败。驱动声明支持的枚举及 `--discover-only` 输出仅说明类接口。真实撮合优先级、拒单语义、延迟回报与费用由场所回报验证。

## UAT 与生产会话

私有驱动实例通过 `pg_execution_environment` 返回 `uat` 或 `live`。该值应根据当前实际连接的 FIX 会话、账户和内网路由得出。内部部署分别提供 UAT 和生产凭据、网络出口策略以及数据卷。公开配置不会暴露具体路由信息。做市驱动声明 `pg_post_only_supported = True`；私有对冲驱动声明 `pg_bounded_limit_supported = True`，代表它可传送具有绝对执行价格边界的限价单。两类驱动均须实现下述两个认证查询。仅在 UAT 双方会话和网关回报确认这些语义后签署验收证据。

## 行情、报单与查询契约

- 驱动以 Hummingbot 的交易对名提供盘口、时间/更新游标、交易规则、可用余额和累计余额。行情缺口、断线与过期须让策略观察到无效或停滞状态。逐对映射场所的最小量、最小金额、最大量、价格和数量精度。
- 私有做市驱动在验证撮合网关的 post-only 行为后声明 `pg_post_only_supported = True`。用 UAT 构造会穿价的被动委托，取得场所的拒单或仅挂单证据。Binance 的参考请求为 `type=LIMIT_MAKER`。KuCoin 的参考对冲请求为带价格上限或下限的普通限价单，使用 `clientOid` 追踪，有余量时按策略超时撤单。KuCoin 默认连接器对该订单类型采用场所默认有效期。场所侧原生 IOC 需由另行验收的驱动实现。[Binance 请求构造](https://github.com/hummingbot/hummingbot/blob/3351adad0a09f6a57a202219d3e52fe794672421/hummingbot/connector/exchange/binance/binance_exchange.py) · [KuCoin 请求构造](https://github.com/hummingbot/hummingbot/blob/3351adad0a09f6a57a202219d3e52fe794672421/hummingbot/connector/exchange/kucoin/kucoin_exchange.py)
- 发单前确定唯一客户端订单号，原样传送至场所并关联返回的场所订单号。将每条部分成交的唯一执行号、最后成交量和成交价、费用金额与币种归一化。保持撤单终结后的订单映射，用同一执行号去重晚到或重传的成交。遇到受理状态未知、累计数量冲突、成交更正或费用不可核验时，保留未决敞口并启动独立对账。[恢复契约](gateway-recovery.md)
- 开机实现异步方法 `pg_confirm_no_open_orders(pair) -> bool`。使用当前认证子账户按交易对查询场所所有活动订单，包括重启前订单和手工委托。仅在可证明完整且为空时返回 `True`。连接器的本地跟踪缓存无法提供跨进程或全账户证明。参考实现签名查询 Binance `GET /openOrders`，或 KuCoin 主域 `GET /api/v1/orders?status=active` 并检查分页总数。发现未托管订单时暂停启动，由账户负责人处理。
- 撤单实现异步方法 `pg_confirm_cancel_quantity(order) -> Decimal`。使用经认证的最终订单回执或持久化执行报告流水，核对子账户、交易对、方向、原始委托量、客户端订单号、场所订单号和已撤终态，再返回扣除基础币费用前的累计成交量。Binance 参考实现以 `symbol + origClientOrderId` 查 `GET /order` 的 `executedQty`；KuCoin 以已确认的场所订单号查 `GET /api/v1/orders/{id}` 的 `dealSize`。本地累计逐笔成交须与该数量一致才能释放未成交部分。查询失败、分页不完整或标识不一致时抛出异常并保留预留额度。KuCoin 的撤单请求确认与成交事件可能乱序。
- 一次 UAT 验收应保存脱敏的创建、部分成交、撤单响应、撤单终态、稍晚送达或重复的成交、最终独立账单，以及网络超时后的客户端号查单。核对累计量与逐笔合计、实际费用与账户净变化，再核对系统允许重新报价或补对冲的时间。部署、风险预算和会话恢复由内网运行手册管理。[内网部署](private-deployment.md)

KuCoin v2.18.0 用户流在 `match` 事件中调用连接器的 `get_fee` 生成费用，REST 成交流水另有实际的 `fee` 和 `feeCurrency`。盘中费用归因可能是估计值。UAT 放行时逐笔核对场所账单、费用币种、基础币净持仓与现金变化；高成交量期间需检查账单分页与执行号连续性，避免单次 500 条的上游查询遗漏成交。[KuCoin 成交与费用处理](https://github.com/hummingbot/hummingbot/blob/3351adad0a09f6a57a202219d3e52fe794672421/hummingbot/connector/exchange/kucoin/kucoin_exchange.py)
