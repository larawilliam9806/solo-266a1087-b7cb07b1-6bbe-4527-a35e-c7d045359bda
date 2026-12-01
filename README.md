# 磁带恢复控制台（Tape Recovery Console）

一个 Flask 恢复页，演示"只有一台磁带机、从多卷备份按顺序取回文件"的场景。
仓库附带四卷本地 TAR 模拟磁带。

## 业务模型

- 一次只挂载一卷磁带；挂载后磁带机只能从**当前位置向卷尾**读取，不能回退。
- 卸载后重新挂载同一卷，读头回到**卷首**；每次挂载都计入挂载次数。
- 网页上最多选择 **8 个文件**，并排定**交付顺序**（选中顺序，可上下调整）。
- 用户为两个资源各设上限：
  - **挂载次数上限**（`max_mounts`）
  - **暂存字节上限**（`staging_limit`）
- 一个文件必须**完整读入暂存**后才能交付；按交付顺序交付后立即释放其暂存占用。
- 求解器在两项上限内寻找恢复方案：优先最少挂载次数，其次最低峰值暂存。
- 找不到方案时明确提示无解，并给出调整建议（最小暂存、不同暂存下的最少挂载数）。
- 可模拟"文件读到一半出错"：该轮立即停止，仅**已交付**的文件开放下载。

## 磁带退役

档案员可在恢复页对任一卷点"申请退役"腾出库位：

- **核验条件**：卷内每个文件都要在其他**在用卷**上有**同路径、同 SHA-256** 的
  合格副本；副本**实际读取**逐字节验证摘要，可以分散在多卷。
- **后台核验**：核验在后台线程进行，查看目录、生成恢复方案无需等核验结束；
  页面轮询任务状态并逐文件展示副本核验结果。
- **拒绝情形**：缺少合格副本，或已开始的恢复任务还需要该卷时，拒绝退役并说明原因。
- **并发安全**：退役提交串行执行并对照当前在用集合复核，并发退役也不会丢掉
  任何文件的最后一份合格副本。
- **退役生效**：目录立即移除该卷，执行旧方案无法再挂载它；状态写入
  `decommissioned.json`（Docker 下存于命名卷 `tape-state`）。移走对应 TAR 并
  重启服务后，其余在用卷仍可正常恢复。

样例卷的冗余设计（`scripts/build_sample_volumes.py` 生成）：

| 卷 | 内容 | 退役结果 |
| --- | --- | --- |
| tape-a | 设计备份，3 个文件在 C/D 卷都有副本 | ✅ 成功（副本分散在两卷） |
| tape-b | 模型备份，无任何副本 | ❌ 拒绝（缺少合格副本） |
| tape-c | 报告/照片 + 术语表副本，仅 1/3 文件有副本 | ❌ 拒绝 |
| tape-d | tape-a 设计文件的冗余副本 | ✅ 可退役，但不能与 tape-a 都退役（保留最后副本） |

退役相关接口：

- `POST /api/decommission` `{ "volume_id": "tape-a" }` → `202` 返回任务（后台核验）；
  立即可判的拒绝返回 `404`（未知卷）/ `409`（已退役、已有进行中任务、有恢复任务在用该卷）。
- `GET /api/decommission/<job_id>` → 任务状态与逐文件副本核验明细。
- `GET /api/decommission` → 最近的退役任务列表。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

`PORT` 环境变量可改宿主机端口：`PORT=9000 docker compose up --build`。

镜像以非 root 用户运行，根文件系统只读，`volumes/` 以只读方式挂载；退役状态
写入命名卷 `tape-state`（`DECOMMISSION_STATE_FILE=/app/state/decommissioned.json`），
重启容器后仍然有效。演示"移走 TAR 重启"：退役成功后删除宿主机
`volumes/tape-a.tar`，`docker compose restart`，其余在用卷仍可恢复。
`docker compose down -v` 会清空退役状态，重置整个磁带库。

### 演示退役

1. 打开 http://localhost:8000 ，在 **A 卷**卡片上点"申请退役"：三个文件的副本
   分散在 C/D 两卷，逐个读取核验通过，目录移除 A 卷（页面自动刷新）。
2. 在 **B 卷**卡片上点"申请退役"：三个文件都没有副本，退役被拒绝并列出原因。
3. 退役 A 卷后再对 **D 卷**申请：设计文件的最后一份合格副本被保留，拒绝。
4. 删除 `volumes/tape-a.tar` 后 `docker compose restart`：目录只剩 B/C/D 卷，
   从 D 卷副本恢复 `atlas/design.md` 仍成功。

## 本地运行（不使用 Docker）

```bash
python3 -m pip install -r requirements-dev.txt
python3 scripts/build_sample_volumes.py        # 生成 volumes/*.tar + manifest.json
python3 -m gunicorn --bind 0.0.0.0:8000 wsgi:app
# 或开发模式：FLASK_APP=wsgi:app flask run
```

## 测试

```bash
python3 -m pytest tests/ -q
```

测试覆盖：

- 求解器与**暴力穷举**在 25 组随机小实例上对拍（最少挂载次数完全一致）；
- 前向读取、暂存上限、挂载上限等约束校验；
- 执行器：逐块读取、SHA-256 校验、故障注入、只交付已读全的文件；
- HTTP 接口：参数校验、无解提示、下载权限（未交付文件返回 403）；
- 磁带退役：副本逐字节读取核验（含"清单声称一致但字节被篡改"用例）、
  副本分散多卷、缺副本拒绝、进行中恢复任务阻止退役（申请时与提交时两级）、
  并发/顺序退役保留最后合格副本、状态持久化与移走 TAR 重启后的恢复。

## 目录结构

```
app/
  solver.py        # 精确调度搜索（Dijkstra，字典序：挂载次数 → 峰值暂存）
  catalog.py       # 样例卷清单加载、TAR 完整性校验、退役状态读取
  decommission.py  # 退役任务：后台副本核验、串行提交、运行任务登记
  executor.py      # 按计划回放：挂载 / 前向读取 / 交付 / 故障注入
  __init__.py      # Flask 应用与路由
  templates/       # 页面模板
  static/          # 样式与前端脚本
scripts/build_sample_volumes.py   # 生成确定性样例 TAR 卷 + manifest
volumes/          # 四卷样例磁带（tape-a/b/c/d.tar）与 manifest.json
tests/            # pytest 测试
```

注：退役协调（运行任务登记、任务列表）是进程内状态，镜像以
`--workers 1 --threads 4` 运行，请勿调高 worker 数。
