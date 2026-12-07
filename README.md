# 单件展品 · 环拍排图台（Flask + SQLite + Docker Compose）

展品更换夹具后，摄影师希望继续复用前几批转盘照片。本应用为**单件展品**提供一个环拍排图页：

- 上传至多 **24 张**照片，逐张填写**度盘整度读数**，并按**批次**登记标定：
  - 展品**正对镜头时的度盘读数 R₀**；
  - **读数增大时转盘的转向**（俯视顺时针 / 逆时针）。
- 固定 **0°、30°、…、330° 共 12 个角位**，每位排一张；
  照片换算角与角位的**圆周角差 ≤ 20°** 才可配对；**每张照片只用一次**。
- 已**确认且仍合规**的配对作为硬锁定；求解器对其余照片/角位做
  **最大基数匹配（有图角位尽量多）**，并列时可在页面选择
  **「优先少换图」** 或 **「优先减小总角差」**，页面始终注明当前选法。
- **更正某批标定（或单张读数）后**，自动解除因此失效的确认并整体重排；
  **旧页面提交确认**时携带状态版本号，服务端按最新标定、当前排图与已确认配对
  重新核对，任一不过即拒绝（409/422）并回滚，**当前排图原样保留**。
- 页面展示每个角位的照片、来源批次、原始读数→换算角、角差，
  并列出**欠拍角度**（附全库最近照片提示）。
- **卡内原片核对页**：选目标批次与相机卡上的 **1–24 张原片**，浏览器只提交
  **文件名 + 原片 SHA-256**（原片字节不上传）；服务端逐张读取**实际存放的原片内容**
  比对，标出**本批已有 / 仅在别批（列出批次）/ 库里未找到**，改名仍能认出、
  同名异图另作提示；**已登记但原片读不到**的记录不能算作已有。
  核对期间上传/删除照常办理；若核对依据在出结果前有变，结果标为**过期**，
  可沿用已选照片**一键再查**。只有每张原片在目标批次都核对成功才显示**齐全**。
- 全部状态存于 **SQLite**（`ring.db`），照片与缩略图落盘；
  提供 **Docker Compose** 一键启动。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
# 在项目根目录（本文件所在目录）
docker compose up --build -d

# 查看日志
docker compose logs -f ring-arranger

# 打开页面
#   http://localhost:8000
# 健康检查
curl http://localhost:8000/healthz
```

- 容器内 Gunicorn 监听 `8000`；宿主机默认映射 `8000`。
  改端口：`HOST_PORT=18080 docker compose up -d`（或 `cp .env.example .env` 后修改）。
- 数据持久化在命名卷 `ring-data`（容器内 `/data`）：
  `/data/ring.db`（SQLite）、`/data/uploads`（原图）、`/data/thumbs`（缩略图）。
  重建容器不丢数据；`docker compose down -v` 才会删除卷（谨慎）。
- 正式对外使用请设置 `SECRET_KEY`（见 `.env.example`）。
- 停止：`docker compose down`。

> 镜像基于 `python:3.12-slim`，依赖见 `requirements.txt`
> （Flask 3.1.1、gunicorn 23.0.0、Pillow 11.3.0）。
> 容器以单 Gunicorn worker + 8 线程运行，配合 SQLite `BEGIN IMMEDIATE`
> 短事务与 WAL，避免多 worker 写竞争。

## 2. 本地直接运行（不用 Docker）

需要 Python 3.11+：

```bash
python3 -m pip install -r requirements.txt   # 如系统禁止直接装，可加 --user 或用 venv

# 方式 A：Flask 开发服务器（默认 0.0.0.0:8000，数据在 ./data）
python3 wsgi.py

# 方式 B：与容器一致的 Gunicorn
DATA_DIR=./data python3 -m gunicorn --workers 1 --threads 8 \
  --bind 0.0.0.0:8000 wsgi:app
```

可用环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | 项目下 `./data` | SQLite 与照片目录 |
| `DATABASE_PATH` | `$DATA_DIR/ring.db` | 一般无需单独设置 |
| `SECRET_KEY` | 内置开发默认值 | Flash 会话签名，生产必须改 |
| `MAX_FILE_MB` | `12` | 单张照片大小上限 |
| `MAX_CONTENT_LENGTH` | `300MB` | 单次请求体上限 |
| `HOST_PORT` | `8000` | 仅 Compose 端口映射使用 |

---

## 3. 页面使用流程

1. **登记批次标定并上传**：在左上表单选择「新建批次」，填写批次名、
   正对镜头读数 `R₀`（整数度）、读数增大时的转向（俯视顺时针/逆时针）；
   逐行选择照片并填写该照片拍摄时的度盘整数读数（可用「多选文件自动建行」，
   再逐行补读数）。也可先在右侧已有批次卡片上更正标定。
2. **查看排图**：12 张角位卡片按 `0°→330°` 排列，显示缩略图、文件名、
   批次、原始读数、换算角位与圆周角差（≤10° 绿、11–20° 琥珀）。
   顶部统计照片数/已排位数/欠拍数/锁定数/总角差。
3. **确认好配对**：点角位卡片上的「确认此配对」，该配对变为 🔒 锁定，
   其余照片按当前选法重新排位；可「解除确认」。
4. **选择并列选法**：顶部单选「优先少换图」或「优先减小总角差」，
   切换后立即重排，页面注明当前准则。
5. **更正标定/读数**：在批次卡片修改 `R₀` 或转向后保存；
   或在照片清单里改单张读数。系统自动解除不再合规的确认并重排，
   页面/接口返回被解除的配对清单。
6. **处理旧页面**：若某个早就打开的页面提交确认，服务端会因版本落后
   （或配对已变动/不合规）拒绝并返回最新快照；页面弹出提示并刷新为最新排图，
   服务器上的当前排图不受影响。
7. **补拍参考**：底部「欠拍角度」列出空角位及全库最近照片的角差与现排位，
   用于判断补拍角度或修正标定。

无 JavaScript 时，所有操作仍可通过页面原生表单（`/ui/*`）完成：
提交后重定向回首页并用 Flash 提示；旧表单提交同样经过服务端核对。

### 3.1 卡内原片核对（从批次入口进入）

1. 在任一**批次卡片**上点「核对卡内原片 →」，或直接打开 `/verify`；
   从顶栏「卡内原片核对」也可进入。从批次卡片进入时目标批次已带入。
2. 在上方确认**目标批次**，点「选择原片…」从相机卡挑 **1–24 张**。
   浏览器在本地用 Web Crypto 计算每张原片的 **SHA-256**（页面显示就绪状态）。
3. 点「开始核对」。请求体只有 `batch_id` 与逐张
   `{filename, sha256}`，**原片字节不上传**；服务器逐张读取库内实际存放的原片
   文件、计算 SHA-256 后比对。
4. 每张结果标注：
   - **本批已有**（目标批次有内容一致的原片；文件名不同会标「改名识别」）；
   - **仅在别批**（列出所在批次名）；
   - **库里未找到**（含“已登记但原片读不到”的记录，后者另列在库内读不到清单）；
   - **同名异图**（库内有同名文件但内容哈希不同，单独提示冲突记录）。
5. 只有**每一张都在目标批次核对成功**才显示「✓ 齐全」；任一张别批/未找到
   即为「未齐全」，并给出各类计数。
6. 核对为只读短查询，期间**上传、删除照常办理**。若在出结果前库内记录有变
   （`state_version` 改变），结果标为**「结果已过期」**并提示；
   点「用已选照片再查一次」会复用内存中已算好的 SHA-256 直接重查，
   无需重新读取相机卡。页面也会在过期时自动沿用同一批已选照片再查一次。
   核对页内可直接另开排图台标签页做上传/删除，不影响核对进行。

> 说明：在原片文件不变的前提下，`SHA-256` 即内容指纹；按内容命中即视为
> “同一张原片”。照片的**批次归属**取决于库内登记，改名不会改变归属。

### 角度换算约定（页面与代码一致）

- 页内角 `α ∈ [0,360)`：**0° = 展品正对镜头**，沿**从上方俯视的顺时针**递增；
  固定角位即 `0,30,…,330`。
- 批次标定 `(R₀, direction)`，照片度盘读数为 `r`：
  - 读数增大对应俯视**顺时针**（`cw`）：`α = (r − R₀) mod 360`
  - 读数增大对应俯视**逆时针**（`ccw`）：`α = (R₀ − r) mod 360`
- 角差 = 圆周最短距离 `min(|α−s| mod 360, 360 − …)`，合格阈值 `20°`
  （即边界 `diff = 20` 也允许）。

---

## 4. 实现内容与关键设计

```
/workspace
├── app/
│   ├── __init__.py      # Flask 应用工厂、配置、启动建库
│   ├── geometry.py      # 角度映射、圆周差、整数读数解析、常量
│   ├── db.py            # SQLite 连接(WAL/FK/busy_timeout)、schema、meta
│   ├── solver.py        # 最大基数匹配 + 字典序并列选法（最小费用最大流）
│   ├── imaging.py       # 魔数识别图片、落盘、Pillow 缩略图(含 EXIF 方向)
│   ├── services.py      # 事务与全部业务规则、旧页核对、快照组装
│   ├── verification.py  # 卡内原片核对：读实际原片算 SHA-256、按批次归类、过期判定
│   ├── routes.py        # 页面、/api/* JSON、/ui/* 表单、/media/*、healthz
│   ├── templates/       # base.html / index.html / _slot_card.html / verify.html
│   └── static/          # app.css / app.js / verify.js（无外部 CDN 依赖）
├── tests/
│   ├── selftest.py      # 107 项断言的自测（进程内或 --live 真实服务器）
│   └── run_selftest.sh
├── wsgi.py              # Gunicorn/Flask 入口
├── Dockerfile
├── docker-compose.yml
├── .dockerignore / .env.example / .gitignore
└── requirements.txt
```

### 数据模型（SQLite）

- `batches(id, name UNIQUE, ref_reading, direction CHECK in cw/ccw, 时间戳)`
- `photos(id, batch_id FK, reading 原始整度, stored_name, original_name,
  content_type, size, thumb_name, created_at)`
- `placements(slot_angle PK CHECK ∈ 12 个角位, photo_id UNIQUE FK ON DELETE SET NULL,
  confirmed, confirmed_at, updated_at)`；启动时补齐 12 行。
  `photo_id UNIQUE` 从数据库层保证一张照片最多占一个角位。
- `meta(key, value)`：`state_version`（每次变更 +1，旧页令牌）、`tie_break`。

### 排图算法（`app/solver.py`）

1. 读取全部照片，按各自批次标定换算 `angle`。
2. 甄别已确认配对：照片存在且 `circldist ≤ 20°` → **硬锁定**，
   从自由图/角位集合摘除；失效项进入 `invalid_locks` 并由服务层清除确认标记。
3. 在自由照片与自由角位间建二分图，仅连合规边。
4. 用**逐次最短路最小费用最大流**（Bellman-Ford 处理残量负边；图 ≤ 38 点、
   ≤ 288 边、流量 ≤ 12）求**最大基数**匹配——即有图角位最多。
5. 并列准则编码进整数边权，一次求解即实现字典序：
   - `stability`（默认）：边权 `1000·换角标记 + 角差`，
     其中换角标记 = 该配对是否不同于**上一版排图**；先最少移动角位数，
     再最小总角差。约束变化前的当前排图本身是可行最大匹配，
     因此该选法下排图具有“粘性”，只在约束变化/锁定变动时被迫移动。
   - `angle`：边权 `100·角差 + 换角标记`，先最小总角差，再最少换图。
6. 落库时先把 `placements.photo_id` 全部置 NULL 再写新配对，
   避免照片跨位移动的中间态触发 `photo_id` UNIQUE 瞬时冲突
   （SQLite 唯一索引中多个 NULL 不冲突）。

### 旧页面确认的核对链（`services.confirm_pair`）

在单个 `BEGIN IMMEDIATE` 事务内依次核对，失败即回滚、当前排图不变：

1. 角位合法、`photo_id` 存在；
2. 提交的 `base_version` == `meta.state_version`（旧页/并发页拦截，409）；
3. 该角位**当前排图**确实是所提交照片（防止旧页配对已被重排移动，409）；
4. 按**最新批次标定**重算角差并要求 ≤ 20°（422）；
5. 无其它已确认配对占用同一照片/角位（409，UNIQUE 兜底）。

成功后写入确认、调用求解器（新确认成为锁定）、版本 +1，返回最新快照。
API 的 409 响应携带 `snapshot`，前端据此无刷新重渲染并显示置顶提示；
表单路由则 flash 错误后重定向回首页。

### 卡内原片核对（`app/verification.py`）

一次核对完全不写库、不写盘，可与其他写操作并行：

1. **入参**：`batch_id` + 1–24 项 `{filename, sha256}`（服务端校验 SHA-256 为
   64 位十六进制，文件名经 `safe_original_name` 清洗）。
2. **读快照**：记录 `basis_version = meta.state_version`，取目标批次与全部
   登记照片（含 `stored_name`）。
3. **逐张哈希实际原片**：打开 `data/uploads/<stored_name>` 分块计算 SHA-256；
   文件缺失/不可读记为空哈希。**不持有写事务**。
4. **哈希后复核**：再查一次库内照片集合；若某记录在核对中被删除，或原片此刻
   已不可读，降级为空哈希 —— 因此“已登记但原片读不到”的记录**不能算作已有**。
   再读 `current_version`；与 `basis_version` 不同即 `stale=True`（结果过期）。
5. **归类**（按内容优先）：
   - 目标批次存在同哈希的可读记录 → `in_batch`；文件名不同 → 标 `renamed`；
   - 否则其它批次存在同哈希记录 → `other_batch`，列出批次；
   - 否则 `missing`。
   - 另外：库内存在**同名但哈希不同**的记录 → `same_name_conflicts`（同名异图）；
     同名但读不到的记录 → `same_name_unreadable`。
6. `complete = 全部条目 in_batch 且非 stale`；库内全部读不到的登记记录列在
   `library.unreadable_records`。

前端（`static/verify.js`）在浏览器本地用 Web Crypto `digest('SHA-256')`
计算所选文件哈希，只 POST 文件名 + 哈希；过期时「用已选照片再查一次」复用
内存中的哈希直接重查，不重新读取相机卡。

### 前端

- 服务端 Jinja 首屏渲染完整排图（禁用 JS 也可用）；
- `app.js` 内嵌最新快照 JSON，确认/取消/选法/读数/删除/上传均走 `/api/*`，
  成功后用同构渲染函数重建角位网格、欠拍列表与照片表；
- 上传行支持逐行选图+读数、多选自动建行、缩略图预览、最多 24 行；
- `verify.js` 负责核对页：本地哈希、提交、结果分类渲染、过期与一键再查；
- 所有文案/样式/脚本本地提供，无 CDN 与外部字体依赖，适合离线内网部署。

---

## 5. HTTP API（节选）

所有 `/api/*` 返回 JSON；错误形如 `{"ok":false,"error":"...","message":"..."}`，
旧页冲突为 `409 error=stale` 且带 `snapshot`。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查 `{"status":"ok"}` |
| `GET /api/state` | 完整快照：版本、选法、批次、照片(含换算角)、12 角位、欠拍、统计 |
| `POST /api/upload` | multipart：重复字段 `photos`+`readings`（按序配对），或表单行 `photo_N`+`reading_N`；`batch_id` 或 `new_batch_name/new_ref_reading/new_direction` |
| `POST /api/batches` | 新建批次 `{name, ref_reading, direction:"cw"\|"ccw"}` |
| `POST /api/batches/<id>/calibration` | 更正标定 `{name?, ref_reading, direction}`，返回 `invalidated` 与最新快照 |
| `POST /api/photos/<id>/reading` | 更正单张读数 `{reading}`（整度），同样解除失效确认并重排 |
| `DELETE /api/photos/<id>` | 删除照片（含磁盘文件与缩略图）并重排 |
| `POST /api/tie-break` | `{mode:"stability"\|"angle"}` |
| `POST /api/slots/<angle>/confirm` | `{base_version, photo_id}` |
| `POST /api/slots/<angle>/unconfirm` | `{base_version}` |
| `GET /verify` | 核对页（`?batch_id=N` 可带入目标批次） |
| `POST /api/verify` | `{batch_id, items:[{filename, sha256}]}`（1–24 项）；返回逐张状态、计数、`stale`、`complete` |
| `GET /media/uploads/<name>`、`GET /media/thumbs/<name>` | 原图/缩略图 |

`/ui/*` 是等价的普通表单端点（供无 JS 与 curl 表单使用），成功/失败均
重定向到 `/` 并带 Flash 消息。

curl 示例（进程已在 `:8000`）：

```bash
# 新建批次并上传 2 张（字段顺序即配对顺序）
curl -s -X POST http://localhost:8000/api/upload \
  -F 'new_batch_name=第一批' -F 'new_ref_reading=0' -F 'new_direction=cw' \
  -F 'photos=@/path/a.jpg' -F 'readings=0' \
  -F 'photos=@/path/b.jpg' -F 'readings=30' | python3 -m json.tool

# 查看快照
curl -s http://localhost:8000/api/state | python3 -m json.tool

# 核对卡内原片：只发文件名 + SHA-256（这里用本地 sha256sum 计算）
curl -s -X POST http://localhost:8000/api/verify \
  -H 'Content-Type: application/json' \
  -d '{"batch_id":1,"items":[{"filename":"a.jpg","sha256":"'"$(sha256sum /path/a.jpg | cut -d' ' -f1)"'"}]}' \
  | python3 -m json.tool
```

---

## 6. 自测与实测结果

自测脚本 `tests/selftest.py` 不依赖 pytest，使用标准断言与自带 PNG 夹具
（有 Pillow 时生成带图案 PNG，并真实走缩略图）。

### 6.1 进程内全套（最终代码，已执行）

```bash
$ python3 tests/selftest.py
...
==== 结果：107 通过，0 失败 ====
```

覆盖：

- **纯逻辑 16 项**：cw/ccw 标定映射、跨 0° 圆周差、整数读数严格解析
  （拒绝 `12.5`/`abc`）；求解器两种并列选法在同一竞争局面下的不同选择
  （稳定性保持上一版交叉配对、角差模式改取总差 20° 的方案）、
  最大基数竞争（唯一覆盖 0° 的照片必须上岗）、合规锁定、超差确认进
  `invalid_locks`、24 照片/12 角位规模下无重复且角差全 ≤20°。
- **端到端 HTTP（Flask test client + 临时 DATA_DIR）**：
  初始状态；新建批次 + 12 张 `0..330` 精确照片 → 12 位全满、总角差 0、
  每位读数精确对应；确认 0°；旧版本确认 → 409 且状态不变；
  同版本错配照片 → 409；标定 `R₀:0→30` 后仅 0° 的已确认配对失效
  （新角 330°、差 30°），重排为整体平移一位且全部 0 角差、确认清零；
  标定后在新页确认 60°，再用旧版 v 提交 90° → 409，服务器版本与锁定保持；
  选法切换/持久化/非法值；24 张上限（第 25 张、单次 25 张均 400）、
  非图片、小数读数、文件/读数数量不一致；读数更正后角位重算；
  原图/缩略图路由 200；删除照片并清理磁盘文件；
  稀疏数据集（2 张 `0°/10°`）→ 填满 2 位、`10°` 照片以**边界角差 20°**
  排到 30°、欠拍 10 个角度且最近提示正确、边界确认通过、读数改远后确认解除；
  白盒篡改 placements 后服务层合规守卫抛 `PairNotCompliantError` 并回滚；
  无 JS 表单 `/ui/tie-break`、旧版 `/ui/slots/0/confirm` 的重定向+Flash；
  **用同一 DATA_DIR 新建应用模拟重启**，照片数/版本/选法/12 角位持久化。
- **卡内原片核对（T11，独立数据集）**：
  A 批 3 张 + B 批 1 张；正常核对 3 本批 / 1 别批 / 1 未找到；别批列出批次名；
  **改名**（文件名不同、内容一致）仍判本批已有并标 `renamed`；
  **同名异图**（库内同名文件内容不同）检出冲突记录，同时仍按内容命中；
  全部本批已有才 `complete=True`，混入一张别批即不齐全；
  **错批**（以 B 批为目标核对 A 批照片）全部 `other_batch`；
  磁盘原片被删后“已登记但原片读不到”判为 `missing` 且不齐全、报告读不到记录数；
  **核对中删图**（在哈希后复核前删掉照片）→ `stale=True` 且被删照片不再算已有；
  **一键再查**同一批 SHA → 删除已生效、结果不再过期；
  核对期间上传照常 201 且新照片可被核到；空 items/非法 SHA/批次不存在/超 24 张
  分别 400/400/404/400；核对为只读（照片数与版本均不变）。

### 6.2 真实 Gunicorn + HTTP（已执行）

```bash
$ DATA_DIR=/tmp/ring-live-data \
  python3 -m gunicorn --workers 1 --threads 8 --bind 127.0.0.1:8123 wsgi:app &
$ python3 tests/selftest.py --live http://127.0.0.1:8123
==== 结果：56 通过，0 失败 ====
```

Live 模式经真实网络栈与 Gunicorn（含 multipart、Pillow 缩略图、SQLite WAL），
跳过仅进程内的表单/重启/独立数据集用例（这些已在 6.1 覆盖）。
访问日志中无 5xx；出现的 400/409 均为用例刻意触发的校验与旧页拒绝。

`GET /` 渲染的批次卡片带「核对卡内原片 →」链接，指向
`/verify?batch_id=<id>`；`GET /verify` 返回 200 且含核对表单。

### 6.3 前端 JS 运行时（jsdom，已执行）

- `node --check app/static/app.js`、`node --check app/static/verify.js` 语法通过。
- 用 jsdom 加载真实服务端渲染页面与真实 `app.js`：首屏 12 张角位卡片、
  24 行照片表、无窗口脚本错误；模拟提交「确认此配对」→
  卡片变为 `is-confirmed`、版本 `11→12`、出现成功提示；
  切换「优先减小总角差」→ 单选高亮与页面说明同步更新（`JSDOM_RUNTIME_OK`）。
- 旧页专项：页面停在 v13，另一操作把服务器推进到 v14 后，
  旧页面提交 30° 确认 → 收到 409，前端用 v14 快照重渲染并显示
  「旧页面确认被拒绝……当前排图保持不变」置顶条；
  服务器版本仍为 14、已确认角位仍为 `[0, 60]`（`STALE_UI_OK`）。
- **核对页专项**（真实 Gunicorn + jsdom + 真实 Web Crypto，库内 24 张含大图）：
  从批次入口 `/verify?batch_id=1` 进入，目标批次已带入；
  选 4 张卡上原片（含改名、同名异图、未登记），本地 SHA-256 全部就绪；
  提交请求体**仅含 `filename` 与 `sha256`**；结果渲染 3 本批已有（其中改名识别、
  同名异图各标出）与 1 未找到，结论「未齐全」；
  **核对期间删除库内一张** → 结果标为过期并显示再查提示，被删照片判未找到；
  点「用已选照片再查一次」→ 复用内存哈希再次请求（未重选文件、未读取卡），
  结果不再过期且已删照片仍未找到（`VERIFY_UI_OK`，17/17 通过）。

### 6.4 表单与 Compose 校验（已执行）

- curl 以**逐行索引字段** `photo_0=@...` + `reading_0=77`  POST `/ui/upload`
  → `302 → /`，照片 23→24；在 `R₀=30/cw` 下读数 77 正确换算为 47°。
- 用 Docker Compose v2.32.4 独立二进制执行
  `docker compose -f docker-compose.yml config`：渲染通过，
  服务/卷/健康检查/环境变量正确；`HOST_PORT=18080` 时端口映射渲染为
  `published: "18080" → target: 8000`。
- `python3 -m py_compile` 对 `app/*.py`、`tests/selftest.py`、`wsgi.py` 全部通过。
- `docker-compose.yml` 用 js-yaml 解析校验：服务/卷/端口映射/环境变量/健康检查结构正确
  （本沙箱无 Docker CLI，无法执行 compose 本身，见 6.5）。

### 6.5 本环境未能执行的部分（如实说明）

- 当前沙箱**没有 Docker 守护进程**（无 `docker`/`docker-compose` 命令、
  无 `/var/run/docker.sock`、无 sudo），因此**未实际执行
  `docker compose build/up`**。已做的替代验证：Compose 文件经 YAML 解析校验；
  应用用 `requirements.txt` 中固定的同版本依赖
  （Flask 3.1.1 / gunicorn 23.0.0 / Pillow 11.3.0，本机 Python 3.11.2）
  在 Gunicorn 下完成全部 HTTP 与 JS 运行时自测。
  Docker 镜像基础为 `python:3.12-slim`，上述依赖均提供 cp312 wheel，
  但**首次在目标 Docker 环境构建仍建议按第 1 节跑一遍并执行
  `./tests/run_selftest.sh --live http://localhost:8000`**。
- 未用真实相机原片（CF/SD 卡）与真实桌面浏览器人工走查；前端行为由 jsdom
  模拟事件验证，视觉细节建议人工过目。
- 核对页依赖浏览器 **Web Crypto**（`crypto.subtle.digest`）。在非 HTTPS 的
  内网地址下部分浏览器会禁用该 API；页面会明确提示改用 `localhost`/HTTPS。
  服务端 `/api/verify` 本身不依赖浏览器能力（curl 等可直接调用）。

---

## 7. 待补事项 / 已知限制

1. **Docker 实机构建验证**：在有 Docker 的机器执行 `docker compose up --build`
   并跑一次 live 自测（本沙箱缺守护进程）。
2. **多用户/鉴权**：当前为单机单展品、无登录；`SECRET_KEY` 有开发默认值。
   若部署到共享网络，请设置强 `SECRET_KEY` 并置于反向代理/访问认证之后。
3. **读数精度**：按需求只接受**整度**读数（严格拒绝小数）；
   若未来度盘可读分，需把角度与容差改为浮点并调整编码权重。
4. **图像增强**：已按 EXIF 方向生成 480px JPEG 缩略图；
   未做更激进的压缩/格式转换（原图原样保存，可直接用于校对）。
5. **导出能力**：暂未提供环拍排图单/CSV/PDF 导出或打印样式优化
   （浏览器可直接打印页面）；后续可加「导出 12 位清单 + 欠拍补拍单」。
6. **规模与并发**：面向单展品 ≤24 照片、12 角位的小工具；
   单 Gunicorn worker + SQLite 足够；若要多实例水平扩展需换外部数据库。
7. **核对的性能**：每次核对都会分块读取库内全部原片重新算 SHA-256（最多 24 张），
   不做哈希缓存。当前规模（每张 ≤12MB）实测单次约 0.1s；如未来原片更大或
   照片更多，可考虑把入库时的内容哈希缓存到数据库（需同步处理文件被外部替换）。
8. **同名异图的判定口径**：以库内登记的文件名（`original_name`）为准，按
   大小写不敏感比较；改名核对时若卡上新名恰好与库内另一张同名但内容不同，
   会同时出现「改名识别」与「同名异图」提示，需人工确认是否放错批次。
9. 运行期数据目录 `data/` 与 SQLite 文件已在 `.gitignore` 中，
   不会进入版本库；交付代码不含测试产生的照片与数据库。
