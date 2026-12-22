# isu-mcp

讓 AI 助理（Claude Code 或其他支援 MCP 的工具）直接查義守大學的三個網站，不用開瀏覽器。

*MCP servers for I-Shou University (Taiwan): Moodle, the student information system, and the public website. Unofficial.*

> **非官方專案**，與義守大學無關，學校也沒有替它背書。請只用自己的帳號，並遵守學校的資訊使用規定。

## 能做什麼

| 網站 | 可以查 | 可以做 |
|---|---|---|
| **Moodle** | 公告、教材、待繳作業、測驗狀態、最近更新 | 下載教材、交作業 |
| **應用資訊系統** | 課表、成績、缺曠、預警、假單（會標出被退回的）、繳費、註冊、課綱、找課程、老師 Office Hour | 填教學意見調查、一年級學習成效問卷 |
| **義守官網** | 最新一頁公告與新聞、活動、整學年行事曆 | — |

接好之後直接用中文問：

- 「我還有什麼作業沒交？」
- 「我的假單有沒有被退？」
- 「這門課的期末考在第幾週？看課綱」
- 「加退選是哪幾天？」

## 安裝

需要 macOS 或 Linux、Python 3.9 以上，不用另外裝套件。只在 macOS 實測過，Windows 還沒支援。

**1. 下載**

```bash
git clone https://github.com/olilllioli287/isu-mcp.git
cd isu-mcp
```

**2. 登入**（在終端機自己輸入，密碼不會顯示在畫面上）

```bash
python3 moodle/get_isu_token.py        # Moodle：只存權杖，不存密碼
python3 netreg/save_netreg_login.py    # 應用資訊系統與官網
```

**3. 接到 Claude Code**

```bash
claude mcp add moodle --scope user -- "$PWD/moodle/run.sh"
claude mcp add netreg --scope user -- "$PWD/netreg/run.sh"
```

重開 Claude Code，輸入 `/mcp` 看到兩個都連上就完成了。

<details>
<summary>其他支援 MCP 的工具</summary>

在設定檔加入，路徑換成你自己的：

```json
{
  "mcpServers": {
    "moodle": { "command": "/你的路徑/isu-mcp/moodle/run.sh" },
    "netreg": { "command": "/你的路徑/isu-mcp/netreg/run.sh" }
  }
}
```
</details>

**4. 建議：送出前一定要問你**

交作業和送問卷都分成「準備」和「送出」兩步。在 Claude Code 的 `settings.json` 加上這段，每次送出都會跳出來讓你確認：

```json
{
  "permissions": {
    "ask": [
      "mcp__moodle__moodle_save_submission",
      "mcp__moodle__moodle_submit_for_grading",
      "mcp__netreg__netreg_submit_survey",
      "mcp__netreg__netreg_submit_learning_survey"
    ]
  }
}
```

用其他工具的話，請確認它也會在送出前問你。

## 帳密和個資放在哪

| 資料 | 位置 |
|---|---|
| Moodle 權杖 | `~/.config/moodle-mcp/token` |
| 應用資訊系統帳密 | `~/.config/isu-netreg/credentials` |

- 兩個檔案都只有你的帳號能讀（權限 600），但**內容沒有加密**。不要在共用電腦上使用，也不要傳給別人。
- 程式只連學校的網站。但 **AI 查到的內容會送到你用的 AI 服務**，成績、假單事由也包含在內，請先看過那家的隱私設定。
- 不想用了，把上面兩個檔案刪掉就好。

交作業預設只能選桌面和下載項目裡的檔案。要加其他資料夾，在 `~/.config/moodle-mcp/upload_dirs` 一行寫一個。

## 還不能做的

- **請假、選課、停修**：工具清單裡看得到，但會回 `not_ready`。
- **官網的舊公告和新聞**：只讀得到最新一頁。

## 刻意不做的

到課簽到、個人基本資料、學籍異動、轉系、EMAIL 設定、就學貸款與助學金。這些頁面寫死在程式裡擋掉。

## 常見問題

- **登入一直失敗**：先用瀏覽器確認帳密正確，再重跑 `save_netreg_login.py`。連續失敗 2 次會自動停止，避免帳號被鎖。
- **出現 `layout_changed`**：學校網頁改版了，請開 issue 附上工具名稱。**不要貼成績、學號或網頁內容。**
- **考試時間**：以老師公告為準，課綱可能沿用去年的日期。

## 測試

```bash
(cd moodle && python3 -m unittest discover -s tests)
(cd netreg && python3 -m unittest discover -s tests)
```

全部離線執行，用的是自編的假資料。

## 來源與授權

- `moodle/` 改自 [Faixiang/Moodle-MCP](https://github.com/Faixiang/Moodle-MCP)（MIT）。加上了交作業的兩段式確認、課程公告、一次查多份作業狀態。
- `netreg/` 為本專案自行撰寫。
- 以 [MIT](LICENSE) 授權釋出。
