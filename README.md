# 美股TOP4推荐（NDX100-S1 每日早报与 $30,000 实操账本）

独立于 `us-stock-kit`（2x 预测对照系统）运行，严格执行第三轮压测冠军 **`NDX_T4_QQQ`** 策略：
- **起始本金**：`$30,000`（`T1 $15,000` + `T2 $15,000`，100% 满仓 1 倍正股零杠杆）
- **股票池**：官方纳指 100 现行成分股（每周自动同步官方最新名单）
- **错峰轮动**：`T1 / T2` 每 10 个交易日换仓一次、错开 5 个交易日（每周刷新一半资金），每批买综合动量前 4 只（单笔约 `$3,675`）
- **自动过滤**：剔除成交额 `< $5,000 万`、波动率 `HV20 > 100%` 妖股、以及未来 3 天内发财报的股票
- **两道止损刹车**：① 个股连破 20 日线 2 天止损；② `QQQ` 连破 50 日线 2 天清仓防守（闲钱停泊 `SGOV`）

## 本地 Web 看板

- 访问地址：`http://127.0.0.1:8766`（与旧系统 `us-stock-kit` 的 `8765` 端口完全隔离）
- 后台常驻服务：`~/Library/LaunchAgents/com.ndx100s1.web.plist`（开机自启、异常自动拉起）
- 手动启动命令（如需前台调试）：
  ```bash
  cd "/Users/didi/Documents/个人文件/stock/ndx100-s1-live"
  ./.venv/bin/python -m src.cli web --host 127.0.0.1 --port 8766
  ```

## 飞书机器人与邮件推送（美股TOP4推荐）

已配置飞书自建应用机器人 **`美股TOP4推荐`**（私聊卡片直推）与 163 邮箱推送，凭据保存在本目录 `.env.notify`（权限 `600`，不入库）。

手动测试推送：
```bash
cd "/Users/didi/Documents/个人文件/stock/ndx100-s1-live"
./.venv/bin/python -m src.cli daily --notify --force-notify
```

## 自动早报定时任务

macOS `LaunchAgent` 位于 `~/Library/LaunchAgents/com.ndx100s1.morning.plist`，每周二至周六北京时间 **08:35** 自动运行、更新 `$30,000` 模拟账本并推送飞书卡片与邮件。
