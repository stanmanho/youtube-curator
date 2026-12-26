# 私人 YouTube 精選筆記（youtube-curator）

> 免費公開閱讀網站：https://stanmanho.github.io/youtube-curator/

用「精選中英文頻道＋過去 7 天自動抓字幕＋AI 完整深度筆記」取代 YouTube 首頁與演算法推薦，把找片浪費的時間降到接近零——大多數影片看完筆記就不需要點原片。

## 日常使用方式

1. **看精選**：手機 Safari 或電腦直接打開 https://stanmanho.github.io/youtube-curator/ （iPhone 可加到主畫面當 App 用）。
2. **用 AI 更新過去 7 天完整深度摘要（零 API 費用）**：打開手機或電腦的 **Antigravity App / Web**，說一句 **「幫我整理今天的 YouTube 精選」**，自動抓過去 7 天新片＋完整字幕 → 寫完深度筆記 → 推送更新到此網站。
3. **純抓最新列表（無 AI 摘要）**：點網站右上角「🔄 重新整理過去 7 天」，或由 GitHub Actions 每天台灣時間 07:30 自動排程更新。

## 常用本機指令

```bash
# 抓過去 7 天新片與字幕
.venv/bin/python curator.py fetch --days 7

# 新增精選頻道（貼網址或 @handle）
.venv/bin/python curator.py add "https://www.youtube.com/@頻道名" --category "深度說書" --lang zh

# 查看／移除頻道
.venv/bin/python curator.py list
.venv/bin/python curator.py remove "頻道名"

# 匯入 Google Takeout 的 subscriptions.csv 做訂閱大掃除
.venv/bin/python curator.py import-takeout ~/Downloads/subscriptions.csv
```
