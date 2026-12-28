# vps-stock-watcher

轻量级美西电信优化线路 VPS 补货监控（GitHub Actions 每 10 分钟执行 + Bark iPhone 推送）。

## 部署只需 3 步

### 1. 新建仓库并推送代码
在 GitHub 创建一个 **Public** 仓库（如 `vps-stock-watcher`，公开仓库享 GitHub Actions 免费无限额度，`BARK_URL` 存在加密 Secret 中不会公开），然后在本目录执行：

```bash
git init
git add .
git commit -m "init: vps-stock-watcher"
git branch -M main
git remote add origin https://github.com/<你的用户名>/vps-stock-watcher.git
git push -u origin main
```

### 2. 填入 `BARK_URL` Secret
打开仓库页面 → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**：
- **Name**：`BARK_URL`
- **Secret**：`https://api.day.app/<你的BarkKey>`（末尾有无 `/` 均可）

### 3. 手动跑一次测试
打开仓库 **Actions** → 选中 **VPS Stock Watcher** → 点击 **Run workflow**：
- 勾选 **仅发送一条 Bark 测试通知**，点击运行，确认 iPhone 收到测试推送。
- （可选）不勾选再跑一次，立即生成初始 `state.json` 基线；之后每 10 分钟自动巡检。
