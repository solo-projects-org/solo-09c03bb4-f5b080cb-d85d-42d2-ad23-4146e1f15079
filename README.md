# 验布热库清理 · 疵点密度报表

FastAPI + SQLite 网页应用：按 UTC 日导入验布结班 CSV、登记疵点密度报表、
对热库中的日明细做“封存”（整日替换为按机台或按布种一种维度的日汇总），
并保证封存前后报表都能正确登记与查询。

- 密度口径：**总疵点数 ÷ 总验布米数**（总米数为 0 时密度为空）
- 日期口径：全部使用 **UTC 日**，格式 `YYYY-MM-DD`
- 并发：SQLite WAL + `BEGIN IMMEDIATE` 短事务，封存过程中登记/查询不阻塞

## 目录结构

```
app/
  db.py            # SQLite 连接、WAL/忙等配置、表结构
  services.py      # 核心业务：CSV 解析/导入、登记校验、封存、查询
  main.py          # FastAPI 路由与异常映射
  static/          # 单页网页（原生 HTML/CSS/JS，无构建步骤）
tests/             # pytest 自测（25 个用例）
samples/           # 三天示例结班 CSV
Dockerfile
docker-compose.yml
demo.sh            # 对着运行中的服务跑完整业务演示
run_local.sh       # 无 Docker 时的本地启动脚本
```

## 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据库存放在命名卷 `inspection-data` 中（容器内 `/data/inspection.db`）。

### 本地 Python（无 Docker 环境）

```bash
./run_local.sh                     # 依赖安装到项目内 .pylibs，不污染系统 Python
# 或手动：
PYTHONPATH=.pylibs INSPECTION_DB=./inspection.db \
  python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 一键业务演示

```bash
./run_local.sh &                   # 先启动服务
./demo.sh                          # 导入→登记→封存被拒→封存成功→登记拦截→查询核对
```

## 网页可试跑的功能

打开 `http://localhost:8000`，页面分四块：

1. **导入结班 CSV**：选 UTC 日 + 文件；重复导入、封存后导入都会收到明确报错。
2. **登记密度报表**：选起止日，机台/布种均可留空；与封存维度冲突时列出冲突日期。
3. **封存一天**：选日期与分组维度；失败时同时给出所选维度和备选维度各自无法供数的报表。
4. **临时查询**：任意起止日与可选机台/布种，按日展示取数来源（明细 / 汇总:维度），
   封存日无法按所选维度取数时明确列出且不计入合计。

## CSV 格式

表头（中英文均可）或无表头四列，顺序为：**机台、布种、验布米数、疵点数**。

```csv
机台,布种,验布米数,疵点数
M1,F-A,100,5
M1,F-B,200,6
```

- 支持 UTF-8（含 BOM）与 GBK 编码；任一行非法则整份文件回滚，不落任何数据。
- 米数为非负数字，疵点数为非负整数。

## 业务规则与实现位置

| 需求规则 | 实现 |
| --- | --- |
| 每天只收一份 CSV | `import_batch` 表每天最多一行；导入用 `BEGIN IMMEDIATE` 串行化（`services.import_csv`） |
| 登记选起止日，机台/布种可选填 | `POST /api/reports`，空串归一化为 `NULL`（`services.create_report`） |
| 密度 = 总疵点 / 总米数 | `services.density`，零米数返回 `null` |
| 封存只留一种维度的日汇总 | `sealed_day` 每天一行；汇总写 `daily_summary`，同事务删除当日全部明细与导入登记 |
| 封存期间仍可登记/查报表 | WAL 允许读写并发；封存为单个短写事务，查询仅走只读 SELECT |
| 封存须能为所有涉及当天的已登记报表供数 | `report_served_by_dimension`：报表的每个筛选条件都必须能落在保留维度上，否则列入障碍清单 |
| 两种分组都不行则分别列出、保留明细 | 409 响应同时含 `unserveable_reports` 与 `alternative_unserveable_reports`，事务回滚 |
| 新报表超出封存日维度则拒绝并指出日期 | `validate_report_against_seals` 逐日检查，409 响应给出每个冲突日及原因 |
| 查询不漏算、不重复 | 按日在明细表/汇总表间互斥分区：未封存日查明细，封存日查汇总；响应逐日标注 `source` |

### 供数判定口径

封存按机台汇总后只保留机台维度，按布种汇总后只保留布种维度。一张报表若带了
保留维度之外的筛选条件，该日数据无法精确取数（忽略筛选会让结果偏大），
因此判定为“无法供数”：

- 按机台封存：带布种筛选的报表无法供数；
- 按布种封存：带机台筛选的报表无法供数；
- 同时带机台+布种筛选的报表，两种封存都无法供数。

## API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/imports` | 表单字段 `day` + 文件 `file`，导入结班 CSV |
| GET | `/api/imports` | 已导入日期列表 |
| POST | `/api/reports` | 登记报表（起止日必填，机台/布种可选） |
| GET | `/api/reports` | 已登记报表列表 |
| GET | `/api/reports/{id}` | 查询报表：逐日数据 + 合计米数/疵点/密度 |
| POST | `/api/seals` | 封存一天 `{day, dimension: machine|fabric}` |
| GET | `/api/seals` | 封存记录及保留的日汇总 |
| POST | `/api/query` | 临时查询，无法取数的封存日单独列出 |
| GET | `/api/meta` | 当前 UTC 日、已知机台/布种 |
| GET | `/healthz` | 健康检查 |

交互式文档：`http://localhost:8000/docs`。

## 自测

```bash
PYTHONPATH=.pylibs python3 -m pytest -q
```

25 个用例覆盖：CSV 解析/整批回滚/重复导入/封存后拒导、封存供数校验与双维度
障碍清单、整日替换后总量不变、登记冲突并指出日期、明细+汇总混合区间不漏不重、
零米数密度为空、GBK 编码、并发导入只有一份成功、封存与登记并发的两种合法交错。
