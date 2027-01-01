# workshop-lite

> 让 AI 帮你写、查、修守望先锋工坊模式（`.ow`）。

装好之后你只需要说话，AI 负责查数据、校验、给改法，必要时直接修成能导入的版本。

**仅支持中文。**

当前版本 **v3.55.0**，更新见 [CHANGELOG.md](./CHANGELOG.md)。

---

## 排查数组、等待和执行顺序

用 `python tools/ws.py runtime --all 模式.ow` 检查数组初始化、搜索下标跨子程序写入、等待重入、异步读写、多人共用下标、倒计时中途预警和资源回收。用 `--all --json` 查看调用路径、缺失定义原因与降级依据。详见[运行时分析](./docs/runtime.md)。

## 排查工坊负载

用 `python tools/ws.py perf 模式.ow` 查找高频循环、逐帧射线和可以复用的数组计算。详见[实机对照与优化建议](./docs/perf.md)。维护者可查看[发布流程](./docs/maintenance.md)。

## 它还知道地图

- **每个模式能用哪些图**：21 个模式、314 条组合，全部经游戏导入验证
- **时段编号**（早晨 / 夜晚 / 傍晚 / 黎明）：19 张图可用，写错会报「无效的地图设置」
- 埃斯佩兰萨、斗兽场两张图的时段编号是坏的（游戏数据缺陷），工具会自动只写地图名

## 装好之后，你能这么用

> **「这个模式导不进去，帮我看看」**
> → 定位到第 44 行：队伍参数不能写「双方」，改成 `所有队伍`

> **「写一个抢点模式，站圈里每秒 +1 分，30 分赢」**
> → 出完整 `.ow`，自带房间设置，能直接导入

> **「这个模式是我从游戏导出的，能修好吗」**
> → 跑 `fix`：合并折行、把「无」改回「全部禁用」、把布尔词 `禁用/启用` 改成 `关闭/开启`、删掉导出吞掉的值，再复校一遍

> **「占领速度能不能调快」**
> → 查设置键的合法范围，给出改法

> **「这段报错是什么意思」**
> → 把游戏报的中文原文反查成具体位置和修法

**不用记命令**——AI 会自己调。想自己动手时看下面的命令表。

第一次用？先看 [5 分钟上手](./docs/quickstart.md)（装 → 导出 → 检查 → 修 → 导入，四步）；遇到报错查 [报错对照手册](./docs/errors.md)。

---

## 30 秒上手

1. **装**

```bash
npx skills add sandsand244263/overwatch-workshop-lite-skills
```

2. **导出你的模式**：游戏里「房间设置 → 总览 → **复制设置**」→ 粘到记事本 → **存成 `.txt`**

> 编码随意：UTF-8、记事本默认的 ANSI(GBK) 都能读。

3. **对 AI 说**：「检查这个文件」

---

## 输出长什么样

```
✓ 找蛋躲猫猫.ow：没发现必改问题（已验 87 条 / 未验 1 类）
  未验：引擎运行时行为
  提示 8 条（不影响导入）
  第 ? 行：预计元素数约 28325，按最坏上界 34840 可能超过 32768（真实值落在上限两侧，只能进游戏核对）
  第 142 行：3 处设置项没有值（第 142, 146, 423 行），都是导出吞值的已知缺陷：补上真实数值即可
  第 683 行：已用扩展点数 3（可用点数取决于大厅设置）…
  …还有 5 条提示
```

有问题时是这样（每条都带改法）：

```
✗ 我的模式.ow：1 个问题会导致导入失败

  ── 必改 ──
  第 111 行：「创建HUD文本」是动作，不能写在等号右边取值；先单独调用它，
            再用对应的值函数取结果（如 上一个文本ID）。游戏会报「"="之后应有一个值」
      → 换成玩家表达式：事件玩家 / 本地玩家 / 所有玩家(所有队伍)
```

**只认「必改」**：那几条不解决，导入一定失败。提示是给你参考的。

---

## 出问题时

| 情况 | 说 / 跑 |
|---|---|
| 不确定环境有没有问题 | `python tools/ws.py doctor` |
| 觉得它报错了（误报） | `python tools/ws.py report 你的.ow` → 生成脱敏片段，贴到 issue（引号里的内容一律换成 `…`，模式名/描述/规则名不会带出去） |
| 文件导不进去、也说不出为什么 | 直接把游戏报错原文贴给 AI |

---

## 能做什么

| 能力 | 说明 |
|---|---|
| **生成** | 按玩法描述出完整 `.ow`，自带房间设置，可直接导入 |
| **审查** | 三层检查：格式 → 数据 ID → 类型，**每条报错附改法** |
| **解释** | 逐条说明事件、条件、状态变量、可见效果 |
| **调试** | 用 `记入查看器` 打点，按最小可疑点收敛，不盲改 |
| **省元素** | 算出当前用量，给出更省的等价写法 |
| **查数据** | 任意元素的官方说明、英雄数值、设置键范围、地图 GUID |
| **出发布文件** | 源码版 + 混淆版，**产物自动复核一遍** |

---

## 校验器查什么

三层，81 个检查函数。

同一句文案刷屏时只印一次（导出文件常见：54 处只有 9 类），给前 6 个行号 + 总处数；
要全部行号用 `check --json`。

**第一层 格式**：括号配对、分号、块结构、函数名、参数个数、变量名只能用英文、变量声明与引用、子程序声明、事件参数行数。

**第二层 数据 ID**（最容易踩的一层）——名字必须属于当前游戏版本：

| 对象 | 数据源 |
|---|---|
| 地图 | 306 行 / 217 个地名（含时段与节日变体） |
| 英雄 | 54 个 |
| 技能 | 196 个 |
| 按钮 | 10 个 |
| 设置键 | 757 个 |
| 事件名 | 14 个 |
| 扩展名 | 11 个 |
| 下拉参数取值 | 74 个带选项的参数，逐一对照 |

> 游戏更新会删改名字，报错只说「"地图("之后应有一个地图名称」，不说是哪张图。校验器直接指出是哪个名字过期了。

**第三层 类型与范围**：玩家槽塞数字、数值槽塞玩家、队伍参数写「双方」、裸字符串没包 `自定义字符串`、设置值越界（`900%` 这种百分比写法也会换算后查）、枚举键写了表外的词、布尔项写了 `开启/关闭` 以外的词、模式名不是工坊里能选到的、全局变量存局部值、结束比赛的动作与模式不匹配、循环里宣告胜负不退出。

**查不出来的（诚实说明）**

| 类型 | 为什么 |
|---|---|
| 行为对不对（循环、计分、HUD 刷新） | 代码里没有「你想干什么」这个信息 |
| 地图与模式是否兼容 | 数据里没有「哪张图有目标点」的对应关系 |
| 元素数精确值 | 差约 3.3%，只用于上限预警 |

这类问题只能开一局验证，经验都在 `docs/pitfalls.md` 与 `data/behavior-notes.tsv`。

---

## 文件结构

```
workshop-lite/
├── SKILL.md                     技能入口：目录契约、入口命令、工作流、生成纪律
├── data/                        游戏导出生成，禁止手改
│   ├── signatures.md              225 动作 + 267 值函数的参数签名（含类型与下拉值）
│   ├── element-types.tsv          505 个元素的类别与返回类型（`check --strict` 的类型诊断用）
│   ├── settings.tsv               367 条设置项：schema / 键 / 类型 / 可选值
│   ├── setting-ranges.tsv         459 个设置键的数值上下界（含英雄技能层）
│   ├── setting-values.tsv         13 个枚举键的合法取值（多 schema 取并集）
│   ├── setting-aliases.tsv        导出显示词 → 导入词（禁用→关闭…），含 Enum 上合法的例外
│   ├── schema-keys.tsv            475 条：schema → 键名，设置项归属的权威来源
│   ├── mode-pages.tsv             1243 行：55 个模式的分页与键顺序（页序/键序取自数据数组下标）
│   ├── hero-pages.tsv             1918 行：54 个英雄的分页与键顺序
│   ├── lobby-keys.tsv             大厅 12 键（数据侧无出处，来自实测样本）
│   ├── mode-schemas.tsv           137 个模式 → 各自的 schema 列表
│   ├── hero-schemas.tsv           135 个英雄 → 各自的 schema 列表
│   ├── maps.tsv                   361 行 + 地名/变体名 + GUID + 变体标记
│   ├── events.tsv                 14 个事件 + 参数位
│   ├── strings.md                 615 条内置 `字符串(...)` 词条
│   ├── defaults.tsv               每个参数省略时的默认值
│   ├── dropdowns.tsv              下拉参数在编辑器里的常用候选值（非唯一合法值）
│   ├── enums.md                   英雄 / 地图 / 下拉选项全集
│   ├── hero-names.tsv             54 行英雄中英名映射（第三方对照用）
│   ├── hero-numbers.tsv           2510 行英雄默认数值（属性/技能/角色被动，带置信度；不参与校验）
│   ├── action-tags.tsv            484 个元素（动作 + 值函数）的功能分类
│   ├── settings-blocks/           8 份实测导入成功的设置块模板
│   └── meta.json                  数据基线：build、导出日期
├── docs/                        数据里没有的知识，手写（29 篇）
│   ├── format-spec.md             格式规范：骨架、硬规则、报错对照（先读这个）
│   ├── samples.md                 三个可运行样例的适用与不适用
│   ├── validator-coverage.md      校验器覆盖清单与已知盲区
│   ├── extensions.md              扩展系统：写法、成本、上限
│   ├── element-count.md         元素计数推导记录
│   ├── syntax.md                  语法参考
│   ├── pitfalls.md                执行机制陷阱：循环、等待、数组、事件
│   ├── patterns.md                设计模式与可套用骨架
│   ├── perf.md                    负载与掉帧排查、实机对照
│   ├── cost-patterns.md           省元素与省性能的手法
│   ├── limits.md                  容量上限 + 元素估算公式
│   ├── settings-map.md            设置界面六分区与层级来源
│   ├── diagnostics.md             注释语法与调试流程
│   ├── ui-notes.md                HUD / UI 排版
│   ├── basics.md                  常识与已知 bug
│   ├── ecosystem.md               周边工具分工
│   └── sources.md                 资料可信度分级
├── tools/
│   ├── ws.py                      唯一入口（见下）
│   ├── core.py                    解析与校验引擎
│   ├── publish.py                 出发布文件（源码版 / 混淆版）
│   ├── element_count2.py          元素数模型（实测标定版）
│   ├── gen_*.py                   从游戏导出重新生成 data/
│   ├── selfcheck_publish.py       混淆产物冒烟测试
│   ├── selfcheck_modes.py         55 个模式全生成一遍自查（生成器与校验器不许打架）
│   └── probes/                    89 正样本 + 95 反向用例（含 4 个可运行样例）；lab/ 是历史证据档，check-all 不扫
├── .github/workflows/check.yml    push 与 PR 自动跑回归
├── .claude-plugin/marketplace.json  Claude Code 市场注册
└── LICENSE                        MIT
```

---

## 命令

```bash
python tools/ws.py intake "这个模式导不进去"          # 用户原话 → 该跑什么/该读什么/该查什么/别做什么
python tools/ws.py doctor                         # 环境自检（Python/数据/编码）
python tools/ws.py check 模式.ow                  # 校验：先列「必改」，再列「提示」
python tools/ws.py check 模式.ow --json           # 结构化输出，给编辑器/CI
python tools/ws.py deliver 模式.ow                # 交付：固定三行（文件/怎么跑/看哪里），有必改不打印
python tools/ws.py devcheck --public              # 公开包回归
python tools/ws.py devcheck --corpus              # 维护机完整回归（发版前必跑）
python tools/ws.py fix 导出的.txt                  # 修成可导入版本，并复校
python tools/ws.py report 模式.ow                 # 误报反馈：生成脱敏的最小复现（不含模式名/内容）
python tools/ws.py probe-template --cells 8        # 生成探针：自带房间设置 + 自停 + 收尾标记 + README
python tools/ws.py probe-run 探针.ow               # 探针一条龙：盯着日志，跑完自动出差异表（不用用户复制）
python tools/ws.py check-all                      # 回归全部样本（89 正 + 95 反例）
python tools/ws.py perf 模式.ow                   # 性能排查与数组复用，--all 展开复核项，--json 供工具读取
python tools/ws.py count 模式.ow                  # 元素数估算
python tools/ws.py scaffold --rule 测试            # 生成最小骨架（默认死斗）
python tools/ws.py scaffold --mode 占领要点 --rule 测试   # 其它模式骨架
python tools/ws.py doc 创建HUD文本                  # 查官方说明
python tools/ws.py doc --search 范围               # 按关键词搜
python tools/ws.py stats 半藏                      # 查英雄数值（默认值参考表，带置信度）
python tools/ws.py nums --field 射速                 # 按字段横查：谁有射速、各是多少
python tools/ws.py stats 半藏 --ability 岚          # 只看某个技能
python tools/ws.py stats 技能 --field 冷却时间       # 跨英雄按字段找
python tools/ws.py settings --mode 死斗            # 生成该模式的设置块
python tools/ws.py explain 应有一个关系运算子        # 报错文案反查
python tools/ws.py fix 导出.txt                                # 修成可导入版本并复校
python tools/ws.py publish 模式.ow --outdir out                # 源码版
python tools/ws.py publish 模式.ow --outdir out --obf all      # 加混淆版（全部选项）
python tools/ws.py publish 模式.ow --outdir out --obf all --budget 24000   # 指定混淆后元素总数
python tools/ws.py baseline                       # 数据基线 vs 游戏版本
python tools/ws.py update-check                   # 查是否有新版
```


## 混淆（发布前）

`--obf` 的每一项都对应 VS Code 插件里的一个混淆动作（对照表见 [docs/ecosystem.md](./docs/ecosystem.md)）：

| 选项 | 做什么 |
|---|---|
| `vars` | 变量/子程序改名，声明和引用同步（`攻击方.xxx` 这种前缀引用也认） |
| `fakevars` | 变量表、子程序表整表重建成 128 条，假名填满，真名混在里面 |
| `rules` | 追加 3 条永不触发的假规则（轻量版） |
| `fill` | 按元素预算铺假规则：查看器警告 + 5 条篡改保护 + 1 元素空规则 |
| `rulenames` | 规则名清空：`规则("名字")` → `规则("")` |
| `comments` | 删注释：`//`、`/* */`、独占一行的 `"…"` |
| `viewer` | 删「记入查看器 / 启用查看器录制 / 禁用查看器录制」动作 |
| `indexes` | 服务端索引 `[21]` → `[(21 * 9 / 9)]`（恒等写法，不赌浮点） |
| `local-indexes` | 客户端计算函数的索引改小数（`[3]` → `[3.27]`） |
| `strings` | 字符串位移到私用区码位，`/* @SKIP_OBFUSCATE_STRING */` 之间不动 |
| `numbers` | 数值改写成 `(n * F / F)`（本项目自有，插件没有） |

几条注意：

- 混淆本身会让元素数上涨；`fill` 会按 `--budget`（默认 32000，上限 32768）把总额度铺满，规则条数上限 11500。
- `strings` 会改变字符串比较（比如比玩家名），这类字符串用 `/* @SKIP_OBFUSCATE_STRING */ … /* @SKIP_OBFUSCATE_STRING_END */` 包起来。
- 混淆产物写完会**再跑一遍完整校验**，不通过就只剩源码版，不会把坏文件递给玩家。


## 如何更新

这个 skill 是拷贝安装，不会自动升级。想更新时重跑一次安装命令即可（覆盖旧版本）：

```bash
npx skills add sandsand244263/overwatch-workshop-lite-skills
```

装好之后也可以让技能自己升级（不用记 npx）：

```bash
python tools/ws.py upgrade --check    # 只看：本地 vX → 远端 vY
python tools/ws.py upgrade            # 真升级，旧文件备份到 .backup-vX
```

**怎么知道该不该更新**

- 每次校验代码时，如果仓库有新版本，会附一行提示（24 小时查一次，没网就静默跳过）
- 游戏更新后跑 `python tools/ws.py baseline`：数据基线跟不上游戏版本，就该更新了
- 也可以手动查：`python tools/ws.py update-check`

---

## 验证与测试

### 生成后自检（必做）

```bash
python tools/ws.py check 你的文件.ow
```

只认 0 error。详见上面「校验器查什么」三层。

### 回归自检

```bash
python tools/ws.py check-all
```

87 正样本 + 92 反向用例。反向用例是**故意写错的文件**，用来测校验器本身：它一报错，说明检查还在；它不报错，说明检查坏了。CI 在每次 push 与 PR 时自动跑（Ubuntu + Windows 双平台）。

```bash
python tools/ws.py calib            # 43 个元素标定样本，偏差必须为 0
python tools/selfcheck_publish.py   # 混淆产物冒烟测试
```

### 已验证到什么程度

| 层 | 状态 |
|---|---|
| 格式（块结构、标点、变量两段、事件行数） | 实测导入通过 |
| 名字与参数（动作 / 值 / 枚举 / 字符串） | 由游戏数据生成，校验器按表判 |
| 设置项的词与归属 | `schema-keys.tsv` + 校验器 |
| 数据 ID（地图/英雄/技能/按钮/设置键/事件/扩展） | 按当前版本表核对 |
| 元素数 | 43 个探针标定；小探针偏差 ±4%，**真实模式一律偏低 4%~19%**（5 个实测：16918/−4.1%、31515/−5.5%、6355/−11.2%、9924/−18.8%、32738/−12.0%）；输出按 ×0.80~1.06 给区间，靠近 32768 时别赌 |
| 运行时行为 | 已实测：未开赛时 `伤害()` 不生效；死亡期间 `伤害()` 不生效；阵亡只清连击不清分数；`宣告玩家胜利` 生效但**结算页上规则继续跑**；HUD 每次创建都新建、同时存活上限 128 条；`设置最大生命值/移动速度` 参数是百分比（100=原值） |
| 真实语料 | 8 个能跑的模式全过一遍，0 必改（见 `docs/pitfalls-*.md` 的实机条目） |

**真实模式验证过**：235 KB 的实战模式（165 条规则）0 error；三个样例与一个从零写的模式实机跑通。

### 可运行样例

`tools/probes/samples/` 里三个完整可导入的最小模式，**先抄后改**：

| 样例 | 覆盖 |
|---|---|
| `sample-periodic.ow` | 全局心跳（持续-全局 + `While(真)` + `等待`） |
| `sample-event.ow` | 事件驱动（击杀计数 + 播报 + 宣告胜利） |
| `sample-countdown.ow` | 条件等待（倒计时到 0 平局） |

每个样例头部写了「适用 / 不要用」。同一件事在工坊里有好几种正确写法，所以给样例而不是单一模板，详见 `docs/samples.md`。

### 自己验一遍：两个验收模式

`tools/probes/lab/acceptance/` 里放着两个「跑一遍就知道这套东西靠不靠谱」的模式：

| 文件 | 跑多久 | 看什么 |
|---|---|---|
| `A1_验收训练场.ow` | ~60 秒 | 分数/连击/HUD/子程序/阵亡是否按预期走 |
| `A2_验收训练场_诊断版.ow` | ~90 秒 | 同上，但每步状态都打一行日志（生命值、最大生命值、分数、连击、HUD 文本 ID） |

导入 → 点开始 → 什么都不用做，跑完直接读结果，两条路都行：

- **看文件（最省事）**：查看器的记录会**自动落盘**成文本文件，
  `C:\Users\<你的用户名>\Documents\Overwatch\Workshop\Log-<日期-时间>.txt`，
  用记事本打开就是屏幕上那些 `[00:01:23] [标签] 内容` 行。
- **看面板**：查看器面板底部「将当前记录复制到剪贴板」，一次复制全文。

装了这套工具的话，`python tools/ws.py readlog` 会直接把最新那个日志读出来
（`--raw` 看全部、`--expect "c1=2"` 直接判对错），不用手动找文件。

预期：每 3 秒一行「自伤 10 → 掉 20」（英雄页 200% × 规则不设 = 相乘），约 45 秒阵亡一次，
25 分时宣告胜利。

> 这俩模式开头会**藏 HUD + 把镜头抬到高空**（`隐藏英雄HUD` / `隐藏游戏模式HUD` / `开始镜头`）。
> 画面里看不到角色，只适合测试，别拿它当模板写正式玩法。

### 已知限制

**先把一句话说清：`check` 全绿不等于保证能导入。** 它只是必要条件——2026-10-26 实测过 9 个自检全绿的文件被游戏整套拒掉（两处格式写法漏检，已修）。真实通过率看第一行。

| 项 | 现状 |
|---|---|
| **首次导入成功率** | **0/10 = 0%**（2026-10-26 基线：那批探针自检全绿、游戏全拒）。这是唯一衡量「省不省事」的数，目标 ≥95% 且连续三轮不掉 |
| 元素数 | 小样本精确（43 个标定）；真实模式**偏低 4%~19%**（倍率 1.04~1.23），只能按上界预警，真实数字以游戏内「显示诊断结果 → 总计元素数量」为准 |
| 语义层 | `持续` 规则不循环、`While(真)` 无退出等，噪声太大，只在 `check --strict` 提示 |
| 地图 × 模式 | 有 21 个模式 × 314 条的地图池（覆盖 14 个模式族），未覆盖的模式退回「无目标点」规则、只报提示；写错图最终仍以实机导入为准 |
| 设置键 × 模式 | 只对**有实机读数**的组合报错（目前 3 条：`随机英雄复生`/`允许切换英雄` 在「决斗先锋」、`随机英雄复生` 在「攻击护送」）。其它组合写错模式仍可能漏——schema 归属 ≠ 导入器接受集 |
| HUD 实时数值 | `大字体信息` 有动效，跟不上每秒刷新；测数值请用 `记入查看器` |
| 扩展点数上限 | 取决于大厅配置，`.ow` 里常常不写，算不出来 |
| HUD 文本 | 每次 `创建HUD文本` 都新建一条（ID 只增不回收），**同时存活上限 128 条**；循环里要「先删后建」 |
| HUD 颜色 | 三个颜色留 `空` 时只显示半透明框、没有字；显式写 `颜色(白色)` 之类 |
| 地图子区域 | 釜山含城区/寺院/体育场，编辑器只有「釜山」一个入口；写 `釜山寺院` 导入会失败 |
| 相机/隐蔽 | 测试时想让画面干净：藏 HUD + `开始镜头` 抬到空白处（`设置不可见` 只对别的玩家生效） |

### 人工验证 prompt

> 创建一个「开始治疗调整」的规则，对事件玩家生效，持续 5 秒，每秒治疗 50

---

## 数据来源

名词表（动作、值函数、枚举、字符串词条）全部来自游戏本体，用 [overtools/OWLib](https://github.com/overtools/OWLib) 的 DataTool 从本机游戏导出：

```
DataTool "<游戏目录>" list-workshop --language zhCN --rcn --json --out=workshop.json
```

- `--language zhCN` 简体中文；`--rcn` 国服客户端
- 导出含 `Actions` / `Values` / `Dropdowns` / `TextOptions` / `Extensions` 五类
- 数据基线：**国服 2.26.0.1.156318**
- 设置项结构另由 `list-game-ruleset-schemas`、`list-gamemodes`、`list-heroes-rulesets` 导出

中文名词同时参考 [XHanL/overwatch-workshop](https://github.com/XHanL/overwatch-workshop)（MIT），一个工坊 VS Code 扩展。感谢 [@XHanL](https://github.com/XHanL)。两者不一致时以游戏数据为准。

### 相关项目

| 项目 | 用途 | 适合查什么 |
|---|---|---|
| [ORPHEUS](https://github.com/leafall903/ORPHEUS) | 社区用 Rust 实现的 OW1 服务端 | [工坊引擎与已知差异](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/docs/WORKSHOP.md)，可对照规则调度、等待和显示逻辑 |
| [OpenWatch](https://ayakamods.com/mods/openwatch-%E2%80%94-overwatch-1-server-launcher.6694/) 与 [EURYDICE](https://github.com/leafall903/EURYDICE) | 社区多人服务端与相关移植项目 | [项目关系与工坊源码对照](docs/ow1-workshop.md)，有共同来源的实现不能算两份独立验证 |
| [OWLib / DataTool](https://github.com/overtools/OWLib) | 游戏数据导出 | 客户端里的元素、枚举和设置项结构 |
| [XHanL/overwatch-workshop](https://github.com/XHanL/overwatch-workshop) | 中文 VS Code 扩展 | 名词对照、补全与语法高亮 |
| [OverPy](https://github.com/Zezombye/overpy) | 工坊编译与反编译 | 对照高级语言和工坊表达式的转换 |
| [Overwatch Script To Workshop（OSTW）](https://github.com/ItsDeltin/Overwatch-Script-To-Workshop) | 脚本编译器 | 对照控制流和变量如何生成工坊代码 |
| [SkyinHand/owatch](https://github.com/SkyinHand/owatch) 与 [owl-CN](https://github.com/qaz075115961/owl-CN) | 早期中文工坊插件 | 追溯历史写法 |

使用 Lite 无需安装这些项目。ORPHEUS 公开的是社区实现，暴雪正式服的工坊源码没有随该项目发布。想知道两边的数组追加为何会得到相同长度、不同内容，见 [OW1 工坊对照与复测方法](docs/ow1-workshop.md)。排查负载请按 [性能分析指南](docs/perf.md) 在目标版本采样。

### 元素成本

不是暴雪公开常量。单价来自 37 个「同模板只改一处」的实机探针：动作 1、字符串 3、数组元素另计、`事件玩家.X` 比 `全局.X` 贵 1、变量下标 +2、三元表达式本体 5……完整表见 `docs/limits.md`。

---

## 安全边界

- 不修改你的 `.ow` 文件
- 不联网取数据，全部参考数据打包在 skill 内，可离线用
- 代码不上传任何外部服务

---

## 版权与合规

- 本技能**不包含**游戏本体文件、美术资源、音频或任何加密材料；只包含从游戏客户端导出的**名称与数值**（动作名、参数、设置项、地图名等），用于辅助撰写与校验 `.ow` 文本。
- 名称、数值与商标归 Blizzard Entertainment 所有；本项目与 Blizzard 无关联、未获其背书。
- 使用前请自备合法购买的游戏副本。本工具不改变、不破解、不绕过游戏的任何运行机制，也不与游戏进程交互。
- 若权利人认为内容不妥，请通过 Issue 联系，会及时处理。

## License

[MIT](./LICENSE)
