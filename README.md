# 丝印工坊出片服务（ScreenShop）

红黑两色丝网印刷的 FastAPI 出片服务：整稿提交红黑矩形 → 自动栅格化两色色版 →
按可印格变化换号 → 编号校验签样 → 两色签齐后打包下载黑白 PNG 色版；
菲林放不下整版时，可按候选行/列切缝做**红黑同步最优分片**，ZIP 内附下刀顺序、
成品原稿坐标和每片红/黑 PNG。数据保存在 SQLite，交付为可直接启动的 Docker Compose。

## 业务规则

1. **固定画布**：每单创建时确定宽高，每边 1–512 格，之后改稿不改画布。
2. **整稿提交**：每次提交都是一份完整图样，矩形按数组顺序**从底到顶**排列；
   红黑矩形共享同一条图层序列，重叠格归上层矩形所属色版；没有矩形覆盖的格为空白，任何色版都不印。
3. **全局遮挡**：红块压在黑块上时，被压格只属于红版，黑版少格；
   **红块移开后黑版可印格恢复，黑版同样需要换号重签**。
4. **编号规则**：每个色版各自维护单调递增编号，首稿为 1；
   改稿时只比较该色**可印格集合**（位图字节），有变才 `+1` 并清除该色签样，无变则保留编号与签样；
   **改回旧图样时编号继续递增、不复用旧号**。
5. **签样**：登记签样必须显式提交所认可的编号，只与该色当前编号一致才受理（409 拒收迟到/旧号签样）。
6. **打包**：红黑两色都对**当前编号**签齐后，才能下载同一稿件的两张色版 PNG（ZIP）。
7. **失败回滚**：改稿在单个 SQLite 事务内完成，任何校验失败整体回滚，原校样与签样照常可用。
8. **分片**：以同一时刻签齐当前编号的红黑两张色版为准。传入单片最大宽高与候选
   竖（列 x）/横（行 y）切缝坐标（横竖各不超过 12 条，0 起算）。每刀沿候选行/列
   **切穿当前片**，切缝在**该片范围内**必须红黑两版都空白（同一条全局切线因此可在
   某片区非法、在另一片区合法，即“局部切缝”）；去掉这一格宽切缝后分成两片。
   全空片立即丢弃且不受上限约束，其余成品片宽高都必须 ≤ 上限；用矩形区间 DP
   在所有可行下刀方案中取**成品片数最少**的一套，片数相同再取**下刀数最少**。
   无解时返回具体原因（哪一个超大片区、哪条缝被哪一版的哪一格挡住等）。
9. **分片交付**：ZIP 标明所用红黑版号，按下刀顺序给出每刀的片区与切缝、每刀分出的
   两片及是否全空丢弃，再列出各成品片的原稿坐标；每片各附一张与该片同尺寸的
   红版 PNG 和黑版 PNG。分片时对两色位图与版号做快照，之后色版改稿不影响历史下载。

## 目录结构

```
app/
  config.py     # 常量与数据库路径（SCREENSHOP_DB 环境变量）
  database.py   # SQLite 连接、建表、事务（含 split_jobs 快照表）
  imaging.py    # 栅格化（全局图层遮挡）、位图、整版/片区黑白 PNG 渲染
  splitting.py  # 分片纯算法：二维前缀和、矩形区间 DP 求最少片、无解诊断、清单文本
  schemas.py    # Pydantic 请求/响应模型（分片字段带常见别名）
  main.py       # FastAPI 路由与业务逻辑（分片方案 / ZIP / 下载 / 演示夹具）
tests/          # pytest 自测：test_service.py（11）+ test_split.py（15）
scripts/
  smoke_e2e.py    # 对运行中服务的出片/签样/打包端到端冒烟
  smoke_split.py  # 分片/局部切缝/无解/下载端到端冒烟
Dockerfile
docker-compose.yml
requirements.txt
```

## 启动（Docker Compose）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# SQLite 数据持久化在命名卷 screenshop-data -> 容器内 /data/screenshop.db
```

浏览器打开 <http://localhost:8000/docs> 即可看到 Swagger UI，直接演示全部接口
（访问 `/` 会自动跳转到 `/docs`）。

## 本地直接运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv   # 若系统缺少 ensurepip，先引导 pip
pip install -r requirements.txt
SCREENSHOP_DB=./data/screenshop.db uvicorn app.main:app --reload
```

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/manuscripts` | 建稿（name、width、height，边长 ≤ 512） |
| GET | `/manuscripts` | 稿件列表 |
| GET | `/manuscripts/{id}` | 稿件详情：两色版编号、可印格数、签样状态 |
| POST | `/manuscripts/{id}/revisions` | 提交整稿/改稿，返回每色是否换号、是否清签 |
| GET | `/manuscripts/{id}/plates/{red\|black}/proof?scale=1..16` | 黑白 PNG 校样（黑=可印格，白=空白），响应头带当前编号 |
| POST | `/manuscripts/{id}/sign` | 签样，body 必须含当前 `version` 与 `inspector` |
| GET | `/manuscripts/{id}/package` | 两色签齐后下载 ZIP（两张 PNG + manifest.txt） |
| POST | `/manuscripts/{id}/split` | **分片**：body 给 `max_width/max_height/vertical_cuts/horizontal_cuts`，回最优方案 JSON（刀序、片区、切缝、成品坐标、`download_url`）；加 `?download=true` 直接回 ZIP |
| GET | `/manuscripts/{id}/splits/{split_id}/download` | 下载某次分片 ZIP（清单 + `plan.json` + 每片红/黑 PNG，版号快照） |
| POST | `/demo/split-fixture` | 一键建好并签齐一个 8×8“局部切缝”演示稿，回稿件号与可直接用的请求体 |

> 兼容别名（默认不在 `/docs` 目录中显示，但可直接调用）：
> `POST /manuscripts/{id}/splits`、`GET /manuscripts/{id}/split?...query`、
> `POST /manuscripts/{id}/split-zip`（直接回 ZIP）、`POST /split`（body 内带
> `manuscript_id`）、`GET /splits/{split_id}/download`。
> 请求字段还接受常见别名：`max_w/maxWidth/width`、`max_h/maxHeight/height`、
> `vertical/columns/cols/x_cuts/xs`、`horizontal/rows/y_cuts/ys` 等。

### 分片接口说明

请求体示例（坐标 0 起算；竖刀给列 `x`，横刀给行 `y`；两个候选数组各最多 12 条）：

```json
{
  "max_width": 4,
  "max_height": 4,
  "vertical_cuts": [3, 4],
  "horizontal_cuts": [4]
}
```

- **返回 200**：`feasible=true` 时含 `plate_versions`、`cuts[]`（按下刀顺序，每刀含
  `piece` 片区、`seam` 切缝坐标、`child_a/child_b` 及各自 `empty/discarded`）、
  `pieces[]`（`x,y,x0,y0,x1,y1,width,height`、红黑格数、ZIP 文件名）、`split_id`、
  `download_url`。
- **无解也返回 200**：`feasible=false`，`reason` 给完整中文原因、`blockers[]` 给逐条阻碍；
  若以 `?download=true`（或 `/split-zip`、`Accept: application/zip`）索取 ZIP，
  无解时返回 **422**，`detail` 即原因。
- 两色未签齐当前编号返回 **409**；参数/坐标越界/候选超过 12 条返回 **422**；稿件不存在 **404**。

### 分片 ZIP 结构

```
manuscript_{id}_split/
  manifest.txt   # 版号 + 下刀顺序（片区/切缝/两子片与丢弃标记）+ 成品原稿坐标
  plan.json      # 同一方案的机器可读 JSON
  pieces/
    P01_x0_y0_3x4_red_v1.png
    P01_x0_y0_3x4_black_v1.png
    ...          # 每片两张，像素与该片尺寸一致
```

### /docs 演示流程

1. `POST /manuscripts` 建一个 8×8 稿件，记下返回的 `id`。
2. `POST /manuscripts/{id}/revisions`，body 示例（黑底 4×4，红块压中央 2×2）：
   ```json
   {"rectangles": [
     {"color": "black", "x": 0, "y": 0, "w": 4, "h": 4},
     {"color": "red",   "x": 1, "y": 1, "w": 2, "h": 2}
   ]}
   ```
   响应中黑版 `printable_cells=12`（16 格被红压住 4 格），两色编号均为 1。
3. `GET .../plates/red/proof` 与 `.../black/proof` 查看/下载黑白校样。
4. 两色分别 `sign`（`version: 1`），再 `GET .../package` 下载 ZIP。
5. 再次 `revisions`，把红块挪到 `(6,6)`：红黑两版都 `changed=true`、编号变 2、签样被清；
   此时拿 `version: 1` 去签会得到 409（迟到签样），打包同样 409。
6. 用 `version: 2` 重新签齐后可再次打包。

### /docs 演示分片与下载（最快路径）

1. 调 `POST /demo/split-fixture` → 直接得到一个**已两色签齐 v1** 的 8×8 稿件号
   `manuscript_id` 和 `split_request`（最大 4×4，候选竖缝 `[3,4]`、横缝 `[4]`）。
2. 打开 `POST /manuscripts/{manuscript_id}/split`，填入该稿件号与 `split_request`，
   Execute：返回最优方案——**4 个成品片、3 刀**，下刀顺序为
   横 `y=4` → 上片竖 `x=3` → 下片竖 `x=4`。这正是“局部切缝”：
   `x=3` 在下半段被黑块挡住、只能用于上片；`x=4` 在上半段被红格挡住、只能用于下片。
3. 复制响应里的 `download_url`（`GET .../splits/{split_id}/download`）到浏览器或在
   该 GET 接口 Execute，即可下载 ZIP；也可在 POST 时把参数 `download` 设为 `true`
   一步拿 ZIP（Swagger 会给出 “Download file”）。
4. **无解演示**：另建一个 10×4 稿，提交 `[{"color":"black","x":0,"y":1,"w":10,"h":2}]`，
   两色签 v1 后调 `/split`，body `{"max_width":4,"max_height":4,"vertical_cuts":[3,6]}`：
   返回 `feasible=false` 与原因（`x=3/x=6` 在实心黑条内被黑版占据）；
   加 `?download=true` 则得到 422 和同样的中文原因。

## 数据模型（SQLite）

- `manuscripts`：稿件与固定画布尺寸
- `revisions` / `rectangles`：每次整稿及其从底到顶的矩形留痕
- `plates`：每稿件每色当前编号与可印格位图（1 bit/格，行优先 MSB-first，直接字节比较）
- `signatures`：签样记录及所签编号；色版换号时对应行被删除
- `split_jobs`：每次可行分片的请求参数、方案 JSON、所用版号及两色位图快照，供稳定下载

## 分片算法与正确性

- 把红黑任一色有墨格合成占用网格，建二维前缀和，使“片区是否全空 / 某段切缝是否
  两色全空白”均为 O(1) 查询。
- 状态为片区矩形 `(x0,y0,x1,y1)`，记忆化递归：
  - 退化或全空 → `(片数0, 刀数0)`，直接丢弃；
  - 非空且宽高已达标 → `(1,0)`；
  - 否则枚举片区内所有合法竖/横候选缝，取两子片代价之和再加一刀，
    按 `(最少片数, 最少刀数)` 选最优并记录选择用于重建。
- 同一条候选坐标可在不同子片区分别使用；状态坐标天然来自候选缝与画布边界，
  候选横/竖各 ≤12，状态数有界（边界对量级约 10⁵），最坏实测约 1 秒。
- 重建时按先序输出刀序（父刀先于子刀），因此每条 `cuts[i].piece` 都能在当时的
  “当前片集合”中找到；成品叶按阅读顺序编号。

## 自测与实测结果

```bash
pip install -r requirements.txt pytest httpx
python -m pytest tests/ -q
# 启动服务后另开终端：
SCREENSHOP_DB=./data/screenshop.db \
  python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
python scripts/smoke_e2e.py   http://127.0.0.1:8000
python scripts/smoke_split.py http://127.0.0.1:8000
```

本次交付在开发沙箱中的真实结果：

- `python -m pytest tests/ -q` → **26 passed**（原出片/签样/打包 11 + 分片 15）。
- 用与镜像相同的启动命令在本机起 uvicorn 后，`smoke_e2e.py` 与新增
  `smoke_split.py` 均 **全部检查通过 ✅**；`/docs` 返回 200，`/openapi.json`
  含分片接口与 `SplitRequest` 模型。
- 分片用例覆盖：基础竖切 + ZIP、**局部切缝唯一最优解**、实心宽条**无解原因**、
  无候选缝无解、间距不足时诊断下钻到具体超宽子片、全空边料丢弃、已达标零刀、
  最少片数优先且同片数取最少刀、签齐当前版前置（409）、参数/越界/12 条上限校验、
  字段别名与 query 调用、全空稿 0 片、**片图与整版 proof 裁剪逐像素一致**、
  版号快照不受后续改稿影响、演示夹具与 `/split-zip` 别名。
- 另跑了一个独立交叉验证脚本：对 **4000 个随机小网格**，用“当前片集合”前向
  穷举所有下刀序列求独立最优，与 DP 的可行性/最少片数全部一致；其中 1230 个
  非空最优方案逐条做了刀序前向模拟（目标片存在、切缝局部两色空白、子片坐标、
  最终片集合与尺寸全部相符）。

### 未完成项 / 说明

- 本沙箱**没有安装 Docker / daemon**，因此未能在这里实际执行
  `docker compose build && docker compose up`；已通过 YAML 解析、用锁定版本依赖在
  本机以镜像的同一条 `uvicorn app.main:app ...` 命令实跑验证。Dockerfile 用
  `COPY app ./app`，新增 `app/splitting.py` 会自动进镜像，且无新增依赖。
  为避免复用旧的 `screenshop:1.0.0` 缓存镜像，compose 镜像标签已升到 `1.1.0`。
- 分片 PNG 固定 1:1 格像素（未做 `scale` 放大参数）；分片历史只提供按 id 下载，
  未做列表/删除接口（需求未要求）。
- 坐标与既有矩形接口保持一致，采用 **0 起算半开区间**；未提供 1 基坐标开关。
- 接口无鉴权，与基线服务保持一致。

## 自测覆盖（基线）

覆盖：首稿出片与 PNG 像素、遮挡变化（红块移开黑版换号清签）、无关色版保留编号与签样、
改回旧图样发新号、迟到签样 409、签齐才打包、失败回滚、512 边界与参数校验。
