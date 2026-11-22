# 居家服务公开统计的累计披露复核

区信息公开办的演练资料。统计申请人看到的是公开发布单，人口和沿革底册供内部使用。p23、p24 是两个统计季度的人口范围编号。p23 为 2025 年第三季度，p24 为 2025 年第四季度。跨季身份用同一内部主体编号追踪，不据此假定跨季服务人数相同。区域以代码识别。关系记录中的 identical 和 intersects 分别表示范围相同与已知有交集，后者只有交集范围有单独记录时才知道具体成员。数值字段是十进制整数字符串。请求和草稿可并行到达，时间均为北京时间。发布库的公众可见时间是已经对公众披露的依据。

资料均为合成记录，采用 UTF-8 编码。交换字段、标识和状态见[资料说明](docs/data.md)。

项目使用 Python 3.11.2，资料查看、出数与检测只依赖标准库。在项目目录运行以下命令，可查看各集合的记录数，并检查字段、重复键与跨表引用。

```sh
python3 inspect_records.py
python3 -m unittest discover -s tests -v
```

## 出数与审签工具

`disclosure/` 提供一个可供公开办持续使用的命令行工具。核心约定：

* **计数单位是人**。同季同一人用过多个服务只计一次；服务并集（逗号）、服务交集（`&`）、
  地区并集与全区都按此去重。
* **每条查询保留季度、地理范围、计数单位和人口范围**。审签输出和 `--json` 都带有这些字段。
* **只有明确证据能拼接约束**。identical、partition、disjoint、subset、structural_zero 参与
  推断；intersects 只说明“有交集”，不给出交集成员，因此不产生数值约束。两个口径看起来
  相近并不构成同一个人群。
* **公众可见记录 = 已公告内容（含已撤下与更正前的内容）+ 公开勾稽关系 + 本次实际发布的
  全部内容**。草稿本身不是公开信息，但一旦发布就成为公众知识；已撤下的旧公告仍然算数。
* **保护条件按整条可见记录判断**。受保护单元在全部公开资料、公开总体关系与拟发布结果
  共同约束下，仍须至少保留 `possible_min` 种整数人数。同批多个格子合并判断，精确值、
  区间、合计与勾稽关系都算信息。
* **既有暴露**。接管旧公告时已确认被推得过窄的单元记入既有暴露：不要求恢复规定数量，
  但阻止本次候选进一步收窄；若存在不进一步收窄的粗粒度方案，工具会改选该方案，而不是
  停掉所有查询。
* **合并审签**。多个业务组可以同时准备同一季度；`audit` 按“所有单独可发布的组同时对外
  可见”来判断，报告最小失败集合与涉及的已发资料。
* **遮盖显示**。`cross-table --mask` 对低于保护线的人数统一显示 `*`，不因人数不同而改变
  符号，避免反过来暴露“是否低于某条线”。

### 常用命令

```sh
# 按请求组审签（不可发布时退出码为 2，可发布为 0）
python3 -m disclosure review draft-a
python3 -m disclosure review draft-c --json

# 检查多组草稿合并后是否越过保护线
python3 -m disclosure audit
python3 -m disclosure audit --groups draft-a,draft-b

# 查看公众已掌握的范围（含撤下项），以及某范围涉及哪些已公告资料
python3 -m disclosure published
python3 -m disclosure published --scope newjoint

# 按街区与服务种类出交叉表；--mask 统一遮盖人少单元格
python3 -m disclosure cross-table p24
python3 -m disclosure cross-table p24 --mask

# 既有暴露
python3 -m disclosure exposures
python3 -m disclosure --exposure newprotected exposures

# 某拟稿在什么变化后需重审
python3 -m disclosure rereview draft-a

# 审签通过后登记；登记簿中的已批内容会计入后续组的公开可见记录
python3 -m disclosure --registry registry.json approve draft-a
python3 -m disclosure --registry registry.json review draft-b
```

### 经核实的事实变更

经核实的身份归并或辖区变更可以改变本次采用的事实，而“过去确实公开过什么”仍是外部
已知信息。用 `--merge-facts` 传入变更文件：

```json
{
  "merge_people": [["P001", "P002"]],
  "move_person": [["P013", "E2"]],
  "rename_area": [["E1", "E1N"]]
}
```

`review --merge-facts` 会用变更后的事实重新计算拟发布值，同时保留既有公告作为公众已知
约束。若事实变更与结构零等硬证据直接冲突，工具会报错而不是静默采信。

### 代码结构

* `disclosure/data.py`：装载、字段与引用校验、按人去重的范围计数。
* `disclosure/model.py`：把公众可见信息写成整数约束，推断任一范围的可见整数人数。
* `disclosure/review.py`：出数、候选粒度、保护判定、既有暴露、合并审签与重审指纹。
* `disclosure/cli.py`：命令行入口。
