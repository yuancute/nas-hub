# nas-hub

`station-nas` 统一轻量飞书公共中枢（单容器，多架构 `linux/amd64,linux/arm64`，零公网端口，规则与交互卡片优先，AI 薄层可插拔）。

## 核心能力（Phase 2）

1. **飞书公共底座**
   - WebSocket 长连接收发消息与交互卡片按钮回调（免域名、免反向代理）
   - 支持**私聊**、**专属群**、**话题群（`/bind media` 按主话题路由）**
   - 统一内网推送接口 `POST /api/notify`，供 `quark-auto-save` 及未来所有 NAS 容器直接推卡片通知
   - 可选轻量 AI 兜底（OpenAI 兼容接口，不配 `LLM_API_KEY` 自动静默）

2. **影视上新推荐（各大平台热播新剧 / 新番 / 新片）**
   - 定时推送近期热播新剧、热门动漫、热门电影（默认每日 `19:30`，14 天内自动去重不刷屏）
   - 飞书随时发 `上新` / `新剧` / `新番` / `新电影` / `新综艺` 即刻拉取实时榜单
   - 卡片上每部片自带 **`🔍 搜源`** 按钮，一点直连夸克追更流程

3. **飞书影视追更**
   - 发 `搜 片名`（或在已绑定 `media` 的群/话题直接发片名）→ 调 PanSou 聚合搜夸克源 → 确定性画质打分 + 链接验活 → 飞书卡片选源与分类 → 自动调用 `quark-auto-save` 建任务、套用最佳命名正则、开启 `alist_sync` 同步到本地 `/video` 并立即运行
   - **直接转发夸克分享链接** → 自动解析目录、推荐命名规则，卡片一键选分类入库
   - 发 `追更` / `任务` 查看所有追更任务，支持卡片一键「▶ 同步」或「🔄 换源」
   - 接管 `quark-auto-save` 的 Webhook 事件（新集转存、本地同步、链接失效一键换源、Cookie 过期告警）

## 快速部署（Station NAS）

1. 在 NAS 上准备目录 `/mnt/public/volume1/@home/UID_5000/docker/nas-hub/`，放入 `docker-compose.yaml` 与 `.env`（参考 `.env.example`）。
2. 启动容器后，在飞书开放平台「事件与回调」将事件和回调都选为 **使用长连接接收**，订阅 `im.message.receive_v1` 和 `card.action.trigger` 并发布版本。
3. 将机器人拉入你的飞书群（或在私聊里直接发消息），发送 `/bind media` 完成影视频道绑定。
4. 在 `media-stack/docker-compose.yaml` 的 `quark-auto-save` 环境变量里加入：
   ```yaml
   - NAS_HUB_WEBHOOK=http://nas-hub:8000/api/notify
   ```
   即可接通追更新集与失效告警推送。

## 本地运行测试

```bash
uv venv .venv
uv pip install -r requirements.txt pytest
.venv/bin/pytest -v
```
