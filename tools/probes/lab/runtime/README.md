# 工坊运行时回归 RB2 至 RB10

## 数组、追踪与清理 RB8 至 RB10

用 `python tools/selfcheck_runtime.py` 离线核对九份日志。下面三份记录来自 2027 年 1 月 1 日的单人测试，日志未注明客户端构建号。每组由标签与字段共同定位。保存实际读数供回放，重新实测时若时序发生变化应保留旧记录并分析差异。

| 脚本 | 记录 | 范围 |
|---|---|---|
| [RB8](./RuntimeRB8.ow) | [日志](./RuntimeRB8.log.txt) · [126 项](./RuntimeRB8.expect.tsv) | 43 组。数组写入、过滤与反查、等待、单次赋值、追踪和资源计数 |
| [RB9](./RuntimeRB9.ow) | [日志](./RuntimeRB9.log.txt) · [78 项](./RuntimeRB9.expect.tsv) | 26 组并行观察。部分等待过半在 512 毫秒继续，个别规则到 1008 毫秒才触发 |
| [RB10](./RuntimeRB10.ow) | [日志](./RuntimeRB10.log.txt) · [48 项](./RuntimeRB10.expect.tsv) | 16 组分时观察。三次单独等过半都到终点才继续。另测超时、主动读取、跨规则条件和变量联动 |

复测时每次用一份脚本替换空房间的规则，开启查看器日志，单人出生后保持前台，分别预留 15、12、30 秒。RB8 会临时改变慢动作再恢复，故意测试负下标，并生成和删除一个球体与一个图标。实体增量依次为 1、2、1、0。RB9 和 RB10 的时刻来自游戏内计时，不能换算成服务器负载。脚本中有意触发待复核的写法。

```powershell
python tools/ws.py probe-run tools/probes/lab/runtime/RuntimeRB10.ow --file tools/probes/lab/runtime/RuntimeRB10.log.txt --no-save
```

## 搜索与保护条件 RB7

[测试代码](./RuntimeRB7.ow)在空的单人自定义房间中执行一次。出生后保持前台约 5 秒，查看器应出现开场、11 组数据和收尾。满格与未初始化用例有意将 −1 用作测试数组下标。可在 Lite 根目录离线回放。

```powershell
python tools/ws.py probe-run tools/probes/lab/runtime/RuntimeRB7.ow --file tools/probes/lab/runtime/RuntimeRB7.log.txt --no-save
```

[期望表](./RuntimeRB7.expect.tsv)共 31 项。用 `[标签]字段` 指定查找范围，如 `[vec0]raw` 和 `[vec1]raw`。英雄表就绪后的索引随所选英雄变化，仅要求非负。box 将三个两位数按位置拼接，772233 表示首项从 11 变成 77。详见[适用条件](../../../../docs/runtime.md)。

## 联合探针 RB5b 与 RB6

分别导入 [RuntimeRB5.ow](./RuntimeRB5.ow) 和 [RuntimeRB6.ow](./RuntimeRB6.ow)。RB5b 是拆分顶层逻辑与条件后能导入的修订版，保留 RB5 标记。每份都用空的死斗自定义房间，开启查看器日志，单人出生后保持前台约 20 秒。自动生成两个机器人，看到对应的完成提示即可退出。期望表包含回测基线和只要求出现的观察项。多人顺序不要当作固定规范。

- RB5b 记录 189 项。依次测试下标、跨等待嵌套调用、启动策略、玩家时序、共享下标和事件玩家下标。玩家顺序按栏位号加一编码。
- RB6 记录 223 项。交换机器人生成顺序，补测小数边界、子程序定义位置和启动顺序。轨迹 51、52、53 代表全局标记，10、20、30、40 加栏位分别表示玩家前读、进入写者、完成写者、玩家后读。解读见[运行时分析](../../../../docs/runtime.md)。

```powershell
python tools/ws.py probe-run tools/probes/lab/runtime/RuntimeRB5.ow --file tools/probes/lab/runtime/RuntimeRB5.log.txt --no-save
python tools/ws.py probe-run tools/probes/lab/runtime/RuntimeRB6.ow --file tools/probes/lab/runtime/RuntimeRB6.log.txt --no-save
```

## RB2

单人导入 [RuntimeBatch.ow](./RuntimeBatch.ow)，开始并出生，保持游戏在前台。约 17 秒后看到“工坊行为测试完成 RB2”即可退出。查看器日志需要开启。屏幕只提示完成，所有读数自动记入查看器。此探针不测负载，也不需要第二位玩家。

在 Lite 根目录运行以下命令。可在开局前等待新日志，也可加 `--file 日志路径` 复核指定文件。默认生成同名的 `.readings.md`，本地验证可加 `--no-save`。

```powershell
python tools/ws.py probe-run tools/probes/lab/runtime/RuntimeBatch.ow
```

[期望表](./RuntimeBatch.expect.tsv) 按 2027-01-01 国服 2.26.0.1.156318N 的[完整记录](./RB2.log.txt)固定 48 项数值。首测中 46 项有预设期望，全部符合。o4、o5 首测只做观察，此后按 3 和 6 对比。差异应保留用于研究。按游戏版本保存记录，缺少 RB2 起止标记不能判为完成。

| 项目 | 读数 | 如何判读 |
|---|---|---|
| 等待 | w1 至 w9，各有 in、mid、out | 按恢复、不恢复、持续为真分三组，每组分别测无视、中止、重启。等待 4 秒，第 1 秒关，第 2 秒只恢复第一组。比较进入次数、5 秒时完成数和最终完成数，结合 start 和 finish 的相对时间。 |
| 顺序 | o1 至 o5 | 三次触发，按前置读者、写入、后置读者、采样的顺序排列。先查 o1、o2、o3 都为 3，再看三行 order 和快照和 o4、o5。若前后读者分别为 0/1、1/2、2/3，则和为 3、6。只反映采样点可见性，不足以确定精确帧数。 |
| 数组 | m、v 各 8 项 | 分开测试修改动作和值函数。首次数组追加、再追加空数组均记录长度和两个索引，结合 raw 行的下标 2 和末项判断是否拆包。另查副本和单独追加空数组。 |

`check` 中空数组追加为刻意构造的实验。此处保留正常游戏视角，屏幕完成提示和实验室隐蔽提醒不影响判读。

RB1 试跑时收到服务器关闭提示，没有得到完整日志，无法归因。RB2 移除所有循环和跳转，最终读数每三条动作间隔 0.2 秒。循环配对单独通过离线用例验证。

## 首测结果

计时起点为第一个条件置真。第 1.01 秒变假，第 2.02 秒恢复，等待时长 4 秒。表中为进入次数和最后完成时间。

| 条件 | 无视条件 | 当为假时中止 | 当为真时重新开始 |
|---|---|---|---|
| 变假再恢复 | 1 次，4 秒 | 2 次，6.02 秒 | 2 次，6.03 秒 |
| 变假且不恢复 | 1 次，4 秒 | 1 次，未完成 | 1 次，4 秒 |
| 始终为真 | 1 次，4 秒 | 1 次，4 秒 | 1 次，4 秒 |

重启依赖再次变真。两种读者各触发 3 次，采样时前后计数分别为 0/1、1/2、2/3。不要依赖规则排列来同步跨规则变量。

动作和值函数都将 [3, 4] 展开为两个元素。两种写法单独追加空数组均保持长度 2，已有四项时再追加空数组均保持长度 4。赋值给另一变量的副本仍为两项。以上结论只覆盖本脚本使用的数值数组与全局规则。

离线复核时运行下列命令。重放同一份日志只能验证判读功能，不能算第二轮正式服实测。

```powershell
python tools/ws.py probe-run tools/probes/lab/runtime/RuntimeBatch.ow --file tools/probes/lab/runtime/RB2.log.txt --no-save
```

## 时序与边界

[TimingRB3](./TimingRB3.ow) 和 [BoundaryRB4](./BoundaryRB4.ow) 分别独立导入，按与 RB2 相同的方法保存日志。下列命令离线复核国服 2.26.0.1.156318N 的读数。

```powershell
python tools/ws.py probe-run tools/probes/lab/runtime/TimingRB3.ow --file tools/probes/lab/runtime/TimingRB3.log.txt --no-save
python tools/ws.py probe-run tools/probes/lab/runtime/BoundaryRB4.ow --file tools/probes/lab/runtime/BoundaryRB4.log.txt --no-save
```

- RB3 共 39 项。无等待及等待 0.016、0.032、0.064、0.128 秒五组，前置读者均比写者晚约 16 毫秒，后置读者均相差 0 毫秒。按游戏内计算的毫秒差判读，日志时间戳存在舍入。仅覆盖本次持续全局规则。
- RB4 共 48 项。512 项源数组用值函数或修改动作批量追加，目标 513、768、999 成功，1000、1001、1023、1024 保持长度 512、末项 8。从 999 项单独追加数值 95 得到 1000 项，继续追加 96 后仍为 1000 项、末项 95。直接写下标 1000 或 1023 都使长度达到 1000 且末项变成写入值 88。
- 对照[运行时分析](../../../../docs/runtime.md)时，边界样例出现风险提示是预期结果。一次只运行一份探针。
