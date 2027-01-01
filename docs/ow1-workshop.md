# 从 ORPHEUS 研究工坊执行行为

[ORPHEUS](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/README.md) 面向 OW1 1.74.0.0.104319。社区用 Rust 编写了处理工坊文本的规则引擎，并在显示文本、效果和调整英雄能力时利用游戏自带的脚本。公开源码可解释这套实现的选择。暴雪服务端如何执行同一段工坊代码，仍需在目标版本验证。[引擎说明及已知缺口](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/docs/WORKSHOP.md)

本文的源码链接固定到 `d6c4bfa8`。Lite 对照基线为 OW2 国服 `2.26.0.1.156318`，历史实机记录另列。查文档和运行 Lite 都不需要安装 ORPHEUS。

## OpenWatch 和 ORPHEUS 有什么关系

[OpenWatch v0.1.0](https://ayakamods.com/mods/openwatch-%E2%80%94-overwatch-1-server-launcher.6694/) 的发布说明列出本地游戏、多人联机和自建服务器，也说明部分英雄、技能和模式仍不完整。该项目明确说明发布包不含暴雪源码。仅凭支持相同客户端版本，无法确定两个项目的代码关系。

[EURYDICE 的说明](https://github.com/leafall903/EURYDICE/blob/05aae41cd26078b4addfa558aa69211ddc92b68b/README.md) 给出了另一条明确线索。它从 ORPHEUS 派生，目标是将 OpenWatch 的功能移植到 Rust。对照 EURYDICE `05aae41c` 的 [vm.rs](https://github.com/leafall903/EURYDICE/blob/05aae41cd26078b4addfa558aa69211ddc92b68b/rust/crates/workshop/src/vm.rs) 和 [control_flow.rs](https://github.com/leafall903/EURYDICE/blob/05aae41cd26078b4addfa558aa69211ddc92b68b/rust/crates/workshop/src/control_flow.rs)，忽略换行符后两份文件均与本文 ORPHEUS 基线一致。它们只能算同一份实现证据。此次没有核验 OpenWatch 原始发布包内的工坊代码。

## 哪些问题有了新证据

| 问题 | 能从源码或数据确认什么 | 在 Lite 中怎么用 |
|---|---|---|
| 同一选项在不同语言里叫什么 | [名称表的读取](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/rust/crates/assets/src/workshop_names.rs#L194-L289) 区分动作、值和下拉选项。参数表还能辅助识别函数调用。 | 查词时保留元素种类、参数位置和下拉组。替换名称时保护自定义字符串、注释和变量名。 |
| HUD 和效果如何与客户端衔接 | [显示适配代码](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/rust/crates/sim/src/game_replication/delivery/workshop_ui.rs#L35-L175) 通过字段组合寻找显示脚本，再传入标题、位置等参数。 | 字段可用于设计单变量实验。不能据字段存在判定效果可见，详见[上游已知缺口](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/docs/WORKSHOP.md#known-gaps)。 |
| 嵌套循环的 End 属于谁 | [控制流表](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/rust/crates/workshop/src/control_flow.rs#L49-L106) 用栈匹配分支和循环。 | 校验器与性能分析已共用[块配对](../tools/workshop_flow.py)。例如 `While → If → End` 的唯一 End 关闭内层 If，单看循环数和 End 数会漏掉外层循环。保留 [E-61](./pitfalls-runtime.md) 的提示级别。 |
| 能否照搬负载公式 | [读数实现](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/rust/crates/workshop/src/vm.rs#L1173-L1177) 让当前、平均和峰值调用同一个函数。Lite 的[客户端说明](../data/element-docs.tsv#L433-L435) 分别描述当前值、过去两秒平均值和过去两秒峰值。 | 按[性能分析指南](./perf.md)在正式服做同场景对照。不能从该实现推算每次射线查询、过滤、映射或排序的固定百分比。 |

**跨版本核对实例。** 取上述显示适配代码里的 17 个颜色、16 个效果类型、3 个 HUD 方位、2 个文本截取选项和 1 个效果重算选项，按下拉组与选项低位编号，在 OW2 的 154504、154905、155284、155905、156318 五个快照里都能找到这 39 项。这个结论仅覆盖编号和分组。要测显示效果，仍需在游戏里观察。

**适合固化的回归。** 在 156318 的动作参数中，低位编号 `506A` 涉及 20 个位置，其中 9 处用“无”，11 处用“全部禁用”。可在更新词表时逐一对照 [normalize.py](../tools/normalize.py) 的输出。这个检查验证参数消歧，不能替代导入测试。

## 一个只看数组长度会漏掉的差异

用 [追加子数组反例](../tools/probes/negative/append-subarray.ow) 的“修改全局变量”动作。从 `[1, 2]` 开始，先追加 `[3, 4]`，再追加空数组。表中左列结果来自 [ORPHEUS 的追加路径](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/rust/crates/workshop/src/vm.rs#L1394-L1401)，右列按 [Lite 的 issue 13 历史实测](./rules.tsv#L70) 推导。2027-01-01 在国服 2.26.0.1.156318N 用 [RB2](../tools/probes/lab/runtime/README.md) 复测，右列预期与日志一致。

| 检查点 | ORPHEUS | 按历史实测推导 |
|---|---|---|
| 追加 `[3, 4]` 后 | `[1, 2, [3, 4]]`，长度 3 | `[1, 2, 3, 4]`，长度 4 |
| 再追加空数组后 | `[1, 2, [3, 4], []]`，长度 4 | `[1, 2, 3, 4]`，长度 4 |

复测时每步记录长度、下标 2 的值和末项。另起一组只追加空数组，排除上一步的影响。RB2 另测了值函数“添加至数组”，同样得到下标 2 的值为 3、末项为 4、长度为 4。

## 正式服实验

单人项目可用 [RB2 批量探针](../tools/probes/lab/runtime/README.md)，一次采集 48 项。条件重启在第 2.02 秒重新进入，第 6.03 秒完成。三次采样均观察到写入前后的读者计数差 1。双人视角需另测。

RB3 补测不同等待长度下的读写时差，RB4 区分批量追加、单值追加和下标写入。[运行时分析](./runtime.md)说明这些观察如何用于静态复核。

| 优先问题 | 只改变什么 | 记录什么 |
|---|---|---|
| [等待中的条件翻转](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/rust/crates/workshop/src/vm.rs#L365-L404) | 等待 4 秒，第 1 秒条件变假，第 2 秒恢复。分别选无视、中止、重启，另留条件始终为真的对照。 | 每次进入和完成的时间、5 秒前完成数、最终完成数。只看最终值分不清继续与重启。 |
| [同一步内规则的可见性](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/rust/crates/workshop/src/vm.rs#L355-L404) | 一条规则写入标记，另一条规则以该标记为条件。仅交换规则排列顺序。 | 写入和首次触发的计数、时间和先后次序。时间分辨率不足时保留为未定。 |
| [本地玩家与主机玩家](https://github.com/leafall903/ORPHEUS/blob/d6c4bfa8a1968fb69c49b8f2d306622b42c2a2f9/rust/crates/workshop/src/vm.rs#L1180-L1186) | 两名真人分别查看同一 HUD，再交换房主。 | 分别记录两个视角显示的玩家身份。此处链接只覆盖服务端求值分支，显示端须另测。 |

按照[探针规范](./probe-spec.md)保存游戏版本、最小输入、预期、日志和完成标记。导入失败、执行无效果和日志中断要分别记录。只有完整实测能更新对应版本的行为结论。
