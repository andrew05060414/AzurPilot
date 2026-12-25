# AI 管家：危险操作判定与权限分级

> 让 AI 按一句话目标（例如「这周活动 PT 刷满，物资别低于 5 万」）管理挂机，同时保证它花不掉不该花的东西。
> 权限由服务端策略文件决定，不依赖提示词。数据结构见 [CONTRACT.md](../../../module/steward/CONTRACT.md)。

## 1. 整体流程

```mermaid
flowchart LR
  A[外部 AI 对话] --> G
  S[一句话 tell] --> G
  B[每日规划循环] --> G
  G{策略网关} -->|free| E[快照后写入]
  G -->|ask| T[Andrew 审批]
  G -->|deny| X[拒绝]
  T -->|批准| E
  T -->|拒绝或超时| X
  E --> L[审计日志]
  X --> L
```

所有写入都经过 `module/steward/gate.py` 的 `Steward.submit`。规划循环没有单独的权限，它提出的修改和外部 AI 提出的走同一条路。

## 2. 三个等级

判定依据是「做错了能不能收回来」，不是操作看起来大不大。

| 等级 | 标准 | 例子 |
| --- | --- | --- |
| `free` 直接执行 | 改回去就行，或只花 Andrew 已放开的资源 | 换图、改编队、调停止条件、启停普通任务、魔方 |
| `ask` 先问 | 花稀缺资源，或影响舰船、装备去留 | 退役方式、满仓最高拆到哪级、建造、各类商店、用金色部件强化 |
| `deny` 拒绝 | 不可接受，或属于账号与设备设置 | 花钻石、改模拟器与分辨率、密钥、推送、远程访问 |

规则在 `config/steward/policy.yaml`，自上而下第一条命中生效；**没列出的一律拒绝**。一次请求里只要有一项是 `deny`，整单都不执行。数值可以用 `bounds` 限定范围，超出范围按拒绝处理。

新增配置项时不用急着写规则：没写就是拒绝。确认它做错了能收回来，再加成 `free`。

## 3. 硬护栏

| 护栏 | 做法 |
| --- | --- |
| 钻石 | 会花钻石的开关（军火商用钻石、军火商刷新、功勋商店刷新、宿舍蛋糕）固定 `deny`，审批也批不了 |
| 金色装备 | 满仓最高只能选到精锐（紫）；按金色拆解时只拆 `config/steward/gold_equipment/` 里有图标的，目录里没有图标就一件不拆 |
| 物资底线 | 强化模块点击前核对「当前物资 − 本次花费」；管家把底线调到 5 万以下会被拒绝 |
| 裸设备命令 | `/mcp/steward` 没有 click、swipe、input_text、press_key、adb_shell |
| 绕路 | 配了管家令牌、却没有设 WebUI 密码时，通用 `/mcp` 端点只能用只读工具，改配置、启停、接管设备和点击都返回 `STEWARD_ONLY` |
| 总量 | 管家每天最多写 50 次（含提交审批） |
| 急停 | 新建空文件 `config/steward/STOP`，所有写入和规划停止；删除后恢复 |

游戏自己的二级密码不保护钻石、魔方和未上锁舰船的退役，不能代替上面的护栏。二级密码由玩家本人设置，管家不处理。

## 4. 审批

`ask` 的修改写进 `config/steward/pending.json`，等 Andrew 批准。24 小时没有答复按拒绝处理，过期后再点也不会执行。批准时会按当时的策略重新判定一次。

批准有两条路：本机的 `POST /steward/decide`（微信里的 COO 用），或者带「批准 / 拒绝」按钮的 Telegram 消息。管家 MCP 只能看审批单，不能批，免得 AI 自己批自己。

Telegram 默认不开，启用方法：运行 AzurPilot 的环境里设 `AZURPILOT_STEWARD_TELEGRAM=1` 后重启。机器人令牌和聊天编号从仓库外的文件读，路径见 `module/steward/telegram.py`。

## 5. 目标、规划和日报

目标存在 `config/steward/goals.yaml`（本机文件，不入库），由 `azurpilot_steward_set_goals` 修改：

```yaml
enabled: true
plan_only: true
instance: alas
run_at: ['09:00', '21:00']
goals:
  - 这周活动 PT 刷满，物资别低于 5 万
```

`plan_only: true`（默认）时，定时规划只出日报，不改任何设置；改成 `false` 才会按权限执行。

到点后读目标、资源和排期，交给规划器，逐条提交网关，生成日报。日报存 `log/steward/reports/`，开了 Telegram 就同时发过去；这一轮失败也会发一条说明。`azurpilot_steward_run_cycle` 可以马上跑一轮，默认只预演。

规划和 Telegram 轮询各有一个后台线程，只在配了管家令牌时随 WebUI 启动和停止（`module/mcp/server_sse.py` 的 `StewardBackground`）。导入模块或创建应用不会启动线程。

默认规划器用实例「调试设置」里的大模型接口。换决策服务时实现 `Planner.plan`，接入别的游戏时实现 `Game`，两者都不影响权限判定。

## 6. 一句话调整和撤回

`module/steward/tell.py`。Andrew 说一句「今晚先别打主线，多跑点委托」，模型看状态、全部可调设置和现截的一张游戏画面，定出修改，逐条过网关，返回一段可以直接转给他的文字。问情况就只回答，不改东西；说的是长期要求就同时更新目标。

| 入口 | 给谁用 |
| --- | --- |
| 管家 MCP 的 `azurpilot_steward_tell`、`azurpilot_steward_undo` | 能连上 MCP 的 AI，接法见下 |
| `POST /steward/tell`（`{"said": "…", "dry_run": false}`）、`POST /steward/undo`、`GET /steward/pending`、`POST /steward/decide`（`{"operation_id", "approve", "approver"}`） | 同一台电脑上的程序，非本机直连返回 403 |

管家 MCP 有两种接法：`/mcp/steward/`（Streamable HTTP，新客户端用这个）和 `/mcp/steward/sse`（旧的 SSE）。要带管家令牌；从 Andrew 的 Tailscale 里经 `tailscale serve` 进来的不用。只映射这一个路径，WebUI 和批准审批的 `/steward/*` 不会跟着出去：

```powershell
tailscale serve --bg --https=18453 --set-path=/mcp/steward http://127.0.0.1:25548/mcp/steward
```

撤回以「一句话」或「一轮规划」为单位，连续撤会一次次往前。只改回当前值还等于当时改成的那个值的设置；之后又变过的（任务跑完自己改了下次时间，或者手动改过）保持现状并在返回里列出。那句话留下的、还没批的审批单一起作废。

## 7. 会花东西的两个自动流程

**满仓清理**（`module/storage/storage.py`）：由低到高拆到 `General.StorageFull.DisassembleRarity`，默认最高拆到稀有（蓝），选 `do_not_scrap` 就一件不拆。换装、普通商店、兑换券商店、活动商店都会处理，其他操作残留的满仓弹窗由 UI 导航兜底。商店里清理后会从头重进商店，不按旧坐标继续买。没有可拆的装备就推迟到次日。

**装备强化**（`module/equipment/enhance.py`，任务 `EquipEnhance`，默认关闭）：逐艘检查指定编队，一次升 1 级。等级、花费或材料有一项读不清就跳过这件；升完重新读等级，不是正好加 1 就跳过。

| 设置 | 默认 | 管家权限 |
| --- | --- | --- |
| 启用任务 | 关 | ask |
| `TargetLevel` 目标等级 | 10 | ask |
| `UseGoldParts` 使用金色部件 | 关 | ask |
| `CoinReserve` 物资底线 | 50000 | free，不低于 50000 |
| `MaxUpgrades` 单次最多强化几级 | 10 | free，1–20 |

## 8. 出事怎么查、怎么退

- 先撤回：见第 6 节，不用停实例。
- `log/steward/audit.jsonl`：每次写入、拒绝、审批、规划、一句话和撤回各一行，写入含修改前后的值。`unstick` 是挂机卡住时模型看图救援的记录，见 [notify-llm-logger.md](notify-llm-logger.md) 的 VLM 页面恢复一节。
- `config/steward/snapshots/`：每次写入前的完整实例配置。停掉实例后复制回 `config/<实例>.json` 即可恢复。
- 已经花掉的物资、部件和拆掉的装备退不回来，所以它们放在 `ask` 或受底线约束。

## 9. 活动困难图通关

任务 `EventHard`（`module/event/campaign_hard.py`，默认关闭）：在困难图编队页自动配队，每张困难图打通一次，全部打通后自己关掉。已经打通的图会跳过，打输一场就撤退换下一套队，几套都打不过也会关掉并在日志里说明是哪一张。

配队写在 `EventHard.EventHard.Fleets`，管家可以直接改（free）。每期活动开始时要做的事：

1. 看困难图编队页的限制（每格能放的舰种、平均等级、炮击和装填等数值）。C 图、D 图各共用一套编队。
2. 按章节写配队，从省油到强排几套。1 队跨队支援，2 队负责打完所有战斗。
3. 开启 `EventHard`，跟着日志看结果。

一格写「舰种 舰名/候补舰名」，舰名要和船坞卡片上显示的一样；舰种前加「白皮」只看没有满破的白皮。只会从船坞筛选后的第一页（14 艘）里挑。

上一期的实测（`event_20261216_cn`，2026 年 12 月，六张全部打通）：

| 图 | 限制 | 结果 |
| --- | --- | --- |
| C1、C2 | 1 队战列加重巡、驱逐，2 队不限舰种；等级 70、炮击 500、雷击 400（C1 上读到的） | 低耗队（白皮突击者加卡辛）一次过，五场都是 S |
| C3 | 舰种同上，数值以编队页为准 | 低耗队输在 Boss，换第二套（企业业加鞍山.改、海伦娜.改）通过 |
| D1、D2、D3 | 1 队战列加重巡，2 队航母加轻巡、驱逐；等级 90、炮击 950、机动 600（D1 上读到的） | D 图第一套（企业业加海伦娜.改、鞍山.改）一次过 |

下次照着做：

- 先用现有配队直接开。限制只要还和上表一样，就不用改；不一样时只改对应的那几格。
- 限制按最后一张（C3、D3）来配，前两张自然够。
- 低耗队打不过 C3 的 Boss 属于正常，让它自己换下一套，不用人管。
- 船坞搜索框在模拟器里打不了字，所以靠读卡片上的舰名找船，这一点不要改回搜索。
- 开 `EventHard` 用正在跑的调度器，不要另起进程；另起进程会撞上别的到点任务，打到一半被切走。
- 打通以后，`EventA`、`EventB` 打开就是简单图每日，用 5 队打、2 队跨队。
