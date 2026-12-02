# 雨损袋签领件

收件员登记时确认两只封袋完整，各装同一原张的作品和来源卡，两张原纸恰好各占一袋。两袋来自同一作业和冻结版，四联均已实出，两张均无有效逐联实收。每张原纸和每只袋只可登记一组。普通实收先成立时，整组登记返回 409。封袋登记先成立时，组内原张的普通逐联收件返回 409，且不增加有效实收。原逐联待件查询仍描述普通逐联账，封袋状态按组查询。

## 接口

沿用 README 中的 JSON 和编号约定。新增写请求及回件使用以下字段。

| 入口 | 请求字段 | 成功回件 |
| --- | --- | --- |
| `POST /bag-groups` | `group_id`、`sheet_ids`、`bag_ids`。两个数组各含两个不同编号，数组顺序无配对含义。 | `group_id`、`job_id`、`release_id`、`sheet_ids`、`bag_ids`。 |
| `POST /bag-proofs` | `proof_id`、`bag_id`、`occurrence_id`。实出号对应收件员从该袋内标记读回的原张，作品或来源卡的实出号均可。 | `proof_id`、`group_id`、`attributions`，其中 `attributions` 按袋号列出两袋核定归属。 |
| `POST /bag-claims` | `claim_id`、`bag_id`。 | `claim_id`、`bag_id`、`state`、`receipt`。 |

`GET /bag-groups/{group_id}` 返回登记回件中的字段和 `policy`、`bags`。`bags` 按袋号列出 `candidate_sheet_ids`、`attribution`、`receipt_id`。前者为当前仍可能对应的原张，后两项在未核定或未交付时分别为 `null`。已有核定时，`attribution` 含 `sheet_id`、以 `art` 和 `card` 为键的 `occurrence_ids`，以及核定的 `basis`。`basis` 含首次核定所用的 `proof_id`、`bag_id` 和 `occurrence_id`。一只袋核定时，两只袋同时有确定归属。相符的补报可核回同一归属及首次依据。已知实出号指向组外原张或与既有核定矛盾时返回 409。

## 办理与复领

全服务固定并公布一种口径，查组的 `policy` 以 `bag_first` 表示袋领可先办，以 `protect_named` 表示为登记时已有的具名待领保留对应实物。保留口径下，归属未明时保留所有仍可能兑现该待领的未交袋。补证后只有对应袋继续为具名领取保留，直到该袋实交。登记以后新开的具名待领照常受理，按相同规则续办。没有具名冲突的未交袋须可在补证前交付。

组内原张沿 `POST /claims` 办理。归属未明时仍返回原有 200 和 `waiting`，`receipt` 为 `null`。归属明确且对应袋可交时完成首交。对应袋已经交过时，同一原张的具名领取返回 `already_delivered` 及原首执。组内具名请求办成时保留原来的 `claim_id`、`sheet_id`、`state` 和 `receipt`，并附 `bag_id` 和 `attribution`。`GET /claims/{claim_id}` 仍读该号已提交的结果，待领以同参 POST 续办。

按袋首交返回 `issued`。因具名保护待办时返回 202、`waiting` 和 `receipt: null`。已交袋的新请求返回 200、`already_delivered` 和原首执。按袋请求用 `GET /bag-claims/{claim_id}` 查回已提交结果。查询不交件，待办用同参 POST 续办。柜台领取号只可绑定一个领件对象。

袋的首执在两入口共用，含 `receipt_id`、`first_claim_id`、`issued_at`、`package`。`package` 固定 `group_id`、`bag_id`、`job_id`、`release_id`、两联冻结正文 `pieces` 和 `origin_at_issue`。`pieces` 以 `art`、`card` 为键，各项含 `text`。`origin_at_issue` 含 `candidate_sheet_ids` 和 `attribution`，核定前 `attribution` 为 `null`。之后的补证在查组和具名办理结果中体现，原首执照原样复领。

新增成功写请求返回 200。已绑定号原参重投可复领成功结果，包括失答和重开后。字段无效返回 400，未知引用返回 404，已绑定号改参、失格或业务冲突返回 409。普通张、普通领取回件和既有首执沿用 README 的约定。

## 请求样例

`python3 -B bag_fixture.py` 经原 HTTP 接口生成作业 J1、冻结版 R1，以及尚未普通收件的 S1、S2。S1 的实出为 `art-1`、`card-2`，S2 为 `art-2`、`card-1`。可在测试服务上调用 `bag_fixture.seed_pair(url)` 准备相同起点。

登记 `{"group_id":"G1","sheet_ids":["S1","S2"],"bag_ids":["P","Q"]}`。没有具名待领时，`{"claim_id":"B1","bag_id":"P"}` 可先交 P，首执显示两张候选。补报 `{"proof_id":"E1","bag_id":"P","occurrence_id":"card-1"}` 后，P 属 S2，Q 属 S1。具名领 S2 查回 B1 的原首执，具名领 S1 可交 Q。再次读取 B1，首执和补证前一致。

也可在登记前先具名申请 S1，再办 B1，并用 `card-2` 核实 P。选择具名保留口径时，B1 暂候，认定后 P 可由具名入口兑现。选择袋领先办口径时，B1 先交，具名领取 S1 查回同一次实交。

沿用 `.pointwise-runtime.json` 的接口启动和就绪约定。完成后的 `verify` 核对封袋业务并继续运行完整原回归，`demo` 实际办理封袋领件并展示补证前后的结果。验证失败以非零状态退出。
