# 3 分鐘徹底斷毒設定卡（iPhone ＋ Mac）

只要做完這三步，YouTube 就會從「吃掉你時間的賭場」，變成「只看你主動點菜的學習播放器」。

---

## 第一步：一鍵清空首頁演算法（30 秒｜手機＋電腦同時生效）

這是最強的一招，只要點一次，**iPhone 和 Mac 的 YouTube 首頁會全部變白**，完全停止推送任何推薦影片：

1. 點開 Google 官方設定頁：
   https://myactivity.google.com/product/youtube/controls
2. 找到 **「YouTube 記錄」** → 點 **「關閉」**（選擇「暫停」）。
3. 順手點下方的 **「管理記錄」→「刪除」→「刪除所有時間」**（只清推薦演算法記憶，**不會**刪掉你的訂閱與播放清單）。
4. 重新打開 YouTube 確認：首頁變成一片空白，只剩搜尋列與「訂閱內容」——完成！

---

## 第二步：Mac 瀏覽器裝 Unhook（1 分鐘｜Arc / Brave / Edge 通用）

Arc、Brave、Edge 都是 Chromium 核心，全部可以直接安裝 Chrome 線上應用程式商店的 **Unhook**：

1. 用你的 Mac 瀏覽器打開：
   https://chromewebstore.google.com/detail/unhook-remove-youtube-rec/khncfooichmfjbepaaaebmommgaepoid
2. 點 **「加到瀏覽器」**。
3. 點右上角的 Unhook 圖示，打開這 5 個開關（其餘預設）：
   - **Hide Home Feed**（隱藏首頁推薦）
   - **Hide Video Sidebar / Recommended**（隱藏看片時右邊的相關影片）
   - **Hide Shorts**（徹底消滅 Shorts）
   - **Hide End Screen Feed**（隱藏片尾推薦卡片）
   - **Hide Comments**（隱藏留言區，看需求可留）
4. 把瀏覽器書籤改成：`https://www.youtube.com/feed/subscriptions`（以後直接進訂閱，不進首頁）。

---

## 第三步：iPhone 戒斷設定（1 分鐘｜最關鍵的一步）

手機上 80% 的時間浪費，都是來自「無意識點開 YouTube App → 滑到 Shorts」。

### 推薦做法（徹底根治）
1. **長按 YouTube App →「移除 App」→「刪除 App」**。
2. 改用 **Safari** 看 YouTube：
   - 打開 `https://m.youtube.com/feed/subscriptions` 並登入 Google 帳號。
   - 點底部「分享」按鈕 → **「加入主畫面」**，命名為「YouTube 學習」。
   - 因為第一步已經關閉觀看紀錄，Safari 裡完全沒有首頁誘餌；而且少了 App 的無縫滑動阻力，你只會在「真的想看特定影片」時才打開。
3. **（選配進階）想連網頁版 Shorts 也徹底隱藏**：
   - 在 App Store 裝免費擴充功能 **UnTrap for YouTube**（或 **SocialFocus**），於「設定 → Safari → 延伸功能」開啟，勾選隱藏 Shorts 與相關推薦。

### 若你因為背景播放（Premium）暫時不想刪 App
1. 把 YouTube App **從主畫面移到「App 資料庫」**（不要讓拇指順手點到）。
2. 到 iPhone **「設定 → 螢幕使用時間 → App 限制 → 加入限制」** → 選 YouTube → 設每天 **30 分鐘**，開啟「到達限制時阻擋」。
3. 因為第一步已關閉觀看紀錄，打開 App 首頁會是空的，點底下「訂閱內容」或「稍後觀看」直接看你挑好的片就好。

---

## 日常怎麼配合「私人 YouTube 編輯台」用？

- **平常不要自己去 YouTube 找片**。
- 每隔幾天（或想看片時）跟 AI 說：**「幫我整理今天的 YouTube 精選」**。
- AI 會自動跑 `curator.py` 抓你精選頻道的新片＋字幕，先幫你濃縮成「3 句核心學到什麼＋必看／看摘要就好／跳過」，更新到 `output/index.html`。
- 90% 的片看 20 秒摘要就學完了；剩下 10% 真正值得花時間的，點連結放進「稍後觀看」留到吃飯／運動／通勤時專心看！
