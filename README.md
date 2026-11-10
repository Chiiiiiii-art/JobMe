# JobMe

[![CI](https://github.com/Chiiiiiii-art/JobMe/actions/workflows/ci.yml/badge.svg)](https://github.com/Chiiiiiii-art/JobMe/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Playwright](https://img.shields.io/badge/Playwright-Chromium-green.svg)](https://playwright.dev/)

台灣求職平台自動化監控與評估工具。支援 104、Cake、Yourator、1111 與 yes123，結合個人履歷與自訂標準評分，透過 Discord 推播與 Chrome 擴充功能即時通知。

---

## 核心功能

- **兩階段篩選**：本地條件（地區、職別、排除詞）即時過濾；模型比對履歷吻合度，節省 API 成本。
- **企業背景查核**：串接台灣證交所上市資料與商工登記，自動比對資本額與規模分級。
- **模型備援機制**：支援 OpenRouter、DeepSeek 與本地啟發式規則，遇到配額限制或網路錯誤時自動切換。
- **多平台支援**：整合 104、Yourator、Cake、1111 與 yes123，支援互動瀏覽器通過機器人驗證。
- **Discord 整合**：達標職缺自動推播，支援按鈕觸發巡檢、調整頻率與下載 CSV 報表。
- **Chrome 擴充功能**：瀏覽職缺頁面直接取得評分，結果同步記錄至資料庫與 Discord。

---

## 快速開始

### 1. 安裝環境與套件

```powershell
# 建立並啟用虛擬環境 (Python 3.10+)
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 安裝相依套件與 Playwright 核心
pip install -r requirements.txt
playwright install chromium
```

### 2. 設定環境變數

複製 `.env.example` 為 `.env` 並填入金鑰：

```env
# 評估模型金鑰 (OpenRouter / TypeSafe)
OPENROUTER_API_KEY=your_openrouter_api_key

# 企業分級金鑰 (選填)
DEEPSEEK_API_KEY=your_deepseek_api_key

# Discord 推播 Webhook
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...

# Discord 控制台機器人 (選填)
DISCORD_BOT_TOKEN=your_bot_token
DISCORD_CHANNEL_ID=your_channel_id
```

### 3. 設定履歷與評分標準

```powershell
Copy-Item config/rubric.example.md config/rubric.md
Copy-Item config/profile.example.md config/profile.md
```

- `config/profile.md`：個人學經歷與專長。
- `config/rubric.md`：搜尋關鍵字、排除詞、通知分數門檻與各維度評分標準。

---

## 常用指令

```powershell
# 常駐巡檢（預設每小時一次，同步啟動外掛 API）
python -m jobme --daemon

# 自訂輪詢間隔（秒）
python -m jobme --daemon --interval 7200

# 單次執行
python -m jobme

# 啟動外掛專用 API 伺服器 (預設 127.0.0.1:8000)
python -m jobme --serve

# 指定平台 (104, yourator, cake, 1111, yes123)
python -m jobme --platforms 104,yourator

# 測試模式（不呼叫付費模型、不發送推播）
python -m jobme --dry-run

# 重新計算歷史職缺分數
python -m jobme --retier

# 啟動瀏覽器手動通過驗證（儲存 Cookie）
python -m jobme --setup-browser
```

---

## Chrome 擴充功能

1. 開啟 Chrome 擴充功能頁面 (`chrome://extensions/`)。
2. 開啟右上角「開發人員模式」。
3. 點選「載入未打包項目」，選取本專案的 `extension` 目錄。
4. 於本機執行 `python -m jobme --serve` 或 `python -m jobme --daemon`。
5. 在支援平台開啟職缺頁面，點擊 JobMe 圖示即可查看或即時評分。

---

## 專案結構

```text
JobMe/
├── config/             # 履歷與評分標準設定
├── extension/          # Chrome 擴充功能
├── jobme/              # 核心套件
│   ├── scrapers/       # 各平台爬蟲
│   ├── api.py          # 本地 REST API
│   ├── bot.py          # Discord 機器人控制台
│   ├── company_enricher.py # 企業背景與資本額查核
│   ├── jev.py          # 決策與評估引擎
│   └── notifier.py     # Discord 推播
└── tests/              # 測試套件
```

---

## 測試

執行內建驗證測試：

```powershell
python tests/test_self_check.py
```
