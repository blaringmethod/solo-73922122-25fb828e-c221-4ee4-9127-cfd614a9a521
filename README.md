# 墙纸对花裁料接口

墙纸左右拼接需要对花。本服务根据师傅填写的花距、错花量、首幅顶端花位和各幅净长，
在最多 3 卷同款余卷中，求出**总耗长（含对花剪掉的料头）最少**的裁单；
凭单号确认时做版本校验，出单后只要有一卷被扣过料（即使花位绕回原处）即**整单退回**，
校验通过才在一个事务内一并扣料并更新断口花位。

## 对花与耗料规则（整厘米）

- 花位用 `0 ~ R-1` 的余数表示，沿顺裁方向每前进 1cm 花位 +1（模花距 R）。
- 各幅顶端花位：
  - 第 1 幅 = `first_top`
  - 第 i 幅（i≥2）= `(左邻花位 + offset_cm) mod R`
- 每卷从当前断口（花位 `break_position`）顺裁。下一幅要花位 `t` 时，料头：
  `head = (t - break_position) mod R`（0..R-1，保证花纹对齐），再裁净长。
- 单次耗料 = 料头 + 净长；料头计入耗料。裁完断口花位变为该幅花位。
- 求解器枚举全部“卷分配 + 每卷内裁切顺序”（幅数 ≤7、卷数 ≤3，最大约 18 万个节点），
  取总耗长最小；并列时按用卷数、卷号与幅序做确定性裁决。

## 目录结构

```
app/planner.py   纯函数规划算法（无 IO，可独立单测）
app/db.py        SQLite 表结构、余卷/单据事务、确认版本校验
app/main.py      FastAPI 接口与入参校验
tests/           pytest 单测（21 个）
Dockerfile, docker-compose.yml
```

## Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

SQLite 数据文件在命名卷 `wallpaper-data`（容器内 `/data/wallpaper.db`），
容器重建不丢单。首次启动自动建表并播种 3 卷演示余卷：

| 卷 | 剩余长度(cm) | 断口花位 |
|----|--------------|----------|
| 1  | 600 | 0  |
| 2  | 450 | 20 |
| 3  | 300 | 40 |

本地不用 Docker 时：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## /docs 演示流程

### 1. 出单 `POST /orders`

```json
{
  "pattern_repeat": 50,
  "offset_cm": 15,
  "first_top": 10,
  "net_lengths": [200, 180, 160]
}
```

响应给出单号 `order_id`、各幅顶端花位 `[10, 25, 40]`，并逐卷列出裁哪几幅、
裁切顺序 `cut_sequence`、每次剪掉的料头 `head_trim_cm`、本卷耗料与裁后断口花位。
配不齐返回 `422 / NO_FEASIBLE_PLAN`，且不落单。

### 2. 确认成功 `POST /orders/{order_id}/confirm`

版本一致 → 200，事务内对所用卷一并扣减长度、更新断口花位、`version+1`。

### 3. 演示整单退回

1. 再调一次 `POST /orders` 拿到新单号；
2. 调 `POST /rolls/{id}/adjust` 对该单使用的某卷做一次出单后扣料
   （`new_break_position` 可故意填回原值，模拟花位绕回原处）；
3. 再调确认接口 → `409 / ORDER_RETURNED`，单据置 `returned`，库存分毫不动。
   响应里的 `changed_rolls` 列出出单快照与当前 version/长度/花位的差异。

### 其他接口

- `GET /rolls`、`POST /rolls`（最多 3 卷，第 4 卷 409 拒绝）
- `GET /orders`、`GET /orders/{id}` 查单
- `POST /admin/reset` 重置演示数据

## 测试

```bash
pip install -r requirements.txt pytest httpx
pytest -q
```

覆盖：花位递推与绕回、料头计入耗料、卷内裁切顺序优化、多卷分配、无解、
出单确认扣料、重复确认、出单后扣料（含花位绕回）整单退回、入参校验等 21 项。
另有 300 组随机小算例与全排列暴力实现对照，结果 0 偏差。
