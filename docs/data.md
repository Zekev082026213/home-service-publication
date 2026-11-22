# 资料说明

各集合保存在 `data/`，JSON 对象的 `fields` 为字段列表，`key` 为集合主键，`rows` 为记录数组。各记录值均为字符串，空串含义以各集合的说明为准。

## membership

内部已经确认的人口成员及街区。一个人可以在两个总体中。

主键为 `row_id`，字段为 `row_id`、`universe`、`person`、`area`。

## uses

同人同季使用的服务事实，visit、meal、bath 是服务种类。

主键为 `row_id`，字段为 `row_id`、`universe`、`person`、`kind`。

## scopes

可引用的范围定义。all 是全区，逗号连接的地区或服务使用并集，& 连接的服务使用交集，* 表示总体成员。

主键为 `id`，字段为 `id`、`universe`、`area`、`service`。

## scope_relations

公众已知的总体、地理及结构零约束。partition 指对象互斥且合并为右侧。structural_zero 不涉及人数阈值。

主键为 `id`，字段为 `id`、`kind`、`left`、`right`。

## protection

每个受保护范围最少应有几种可能人数。

主键为 `scope`，字段为 `scope`、`possible_min`。

## archive

已经单独或同时公开的约束。上、下界相同即精确值。withdrawn 是后撤的已公开值。

主键为 `id`，字段为 `id`、`scope`、`lower`、`upper`、`first_seen`、`state`。

## requests

各业务组提交的拟答，request_group 是将一起对外显示的部分。可要求 exact 或 bounds，粗粒度可引用已定义的范围。

主键为 `id`，字段为 `id`、`request_group`、`scope`、`mode`、`at`。
