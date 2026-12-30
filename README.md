# WebSocket-to-UART Hardware Simulator

本專案對應的真實硬體架構如下：

```text
Mac Mini ──(WebSocket)──▶ Raspberry Pi 4 ──(USB UART)──▶ Nano1 (Relay + DFPlayer)
                                         └──(USB UART)──▶ Nano2 (MOS LED PWM)
```

本資料夾是在**尚未取得上述實體硬體之前**所建立的本地 Web 模擬器，不綁定特定硬體，主要目的是先行確認與驗證 **WebSocket 兩端的資料格式與控制協定**（上游 JSON → 規則引擎 → 下游 UART 指令）。

![Web 模擬器畫面](./screen.png)

---

## 1. 設計思路

### 1.1 為何使用角色導向命名（不鎖定硬體）
程式碼與 API 採用 `controller.py`、`/sender`、`/device` 等**角色名稱**，而非直接寫死硬體型號（如 `pi4_bridge.py`、`macmini_sim.py`、`nano_sim.py`），讓未來更換主控板或資料來源時，程式架構與語意依然通用。

目前模擬器各元件與真實硬體的對應關係如下：

| 模擬器檔案 / 端點 | 對應真實硬體 | 負責角色 |
|---|---|---|
| `/sender` 網頁 或 `sender_cli.py` | **Mac Mini** | 上游資料發送端，定時透過 WebSocket 送出 JSON |
| `ws://<host>:8000/ws/input` | **Mac Mini → Raspberry Pi 4** | 上游輸入 WebSocket 介面（資料與控制協定） |
| `controller.py`（`RuleEngine`） | **Raspberry Pi 4** | 中控轉譯器，接收 JSON 並依規則產生 UART 指令 |
| `/device` 網頁（Node1 區塊） | **Nano1**（Relay + DFPlayer） | 執行 `relay:on` / `relay:off`、`player:play 1` / `player:stop` |
| `/device` 網頁（Node2 區塊） | **Nano2**（MOS LED PWM） | 執行 `0`–`255` PWM 亮度控制 |
| `ws://<host>:8000/ws/monitor` | **（僅模擬／除錯用）** | 即時推播 Node1/Node2 狀態與 UART Log 給 `/device` 網頁 |

### 1.2 為何選擇 FastAPI
- **原生支援 WebSocket**（`@app.websocket`），不需像 Flask 額外掛載 SocketIO/Sock 擴充套件。
- **原生 `async/await`**，適合同時處理「上游 WebSocket 資料輸入」、「瀏覽器即時狀態推播」與「下游多組序列埠」。
- **內建 Pydantic 驗證**，直接對輸入 JSON（`date`、`time`、`led`、`co2`）做型別與值域（`0.0 ~ 1.0`）檢查，格式錯誤即時阻擋並回傳原因。
- 內建 `/docs` API 文件，且部署到 Raspberry Pi 4 時效能與資源佔用友善。

### 1.3 狀態變化觸發（Edge-Triggered）與 ACK 設計
上游每次透過 WebSocket 送出 JSON 後，`controller.py` 會回傳一筆確認回執（ACK）：

```json
{"ok": true, "emitted": ["Node2: 179", "Node1: relay:on", "Node1: player:play 1"]}
```

- **`"ok": true`**：代表 JSON 格式正確且通過 Pydantic 驗證；若驗證失敗則回傳 `{"ok": false, "error": "..."}`。
- **`"emitted": [...]`**：代表這筆資料**實際產生並送給下游節點的指令清單**。
- **為何有時是 `[]`**：規則引擎會記住上一次的狀態，**只有狀態或數值真的改變時才送出指令**。
  - 避免 `led > 0.5` 持續成立時，音樂每筆資料都被迫從頭重播。
  - 減少不必要的 UART 流量與 Relay 重複動作。
  - 除錯時可一眼區分「有收到資料但狀態沒變（`ok: true, emitted: []`）」與「有實際觸發硬體（`emitted` 有內容）」。

---

## 2. 現狀與資料對應

### 2.1 目前架構

```text
/sender (網頁) ──WebSocket (/ws/input)──▶ controller.py (FastAPI + RuleEngine)
sender_cli.py  ──WebSocket (/ws/input)──▶        │
                                                 └──WebSocket (/ws/monitor)──▶ /device (網頁)
```

### 2.2 `firmware_mock.json` 規格分析
- 場域鍵值：`penghu`、`dongsha`（各 768 筆，範圍 `2026-07-05 00:00` ～ `2026-08-05 23:00`）
- 更新頻率：固定 **每 1 小時一筆（`3600` 秒）**
- 欄位與值域：
  - `date` / `time`：日期與時間字串
  - `led`：正規化浮點數 `0.0 ~ 1.0`（實際資料範圍 `0.02 ~ 0.9804`）
  - `co2`：布林值 `true` / `false`

### 2.3 目前事件規則與 Arduino 指令對齊

| 輸入條件 | 目標節點 | 對應 Arduino 程式 | 模擬／真實 UART 指令 |
|---|---|---|---|
| `led` (`0.0 ~ 1.0`) | Node2 | `Nano2_MosTest/Nano2_MosTest.ino` | `round(led * 255)`（線性映射 `0–255` PWM 亮度） |
| `led > 0.5` | Node1 | `Nano1_RelayDFPlayer/Nano1_RelayDFPlayer.ino` | 跨過 `0.5` 時送 `player:play 1`；回到 `<= 0.5` 時送 `player:stop` |
| `co2 == true` | Node1 | `Nano1_RelayDFPlayer/Nano1_RelayDFPlayer.ino` | `relay:on` / `relay:off` |

> **尚未實作（下一階段）**：
> - `controller.py` 目前僅將指令寫入記憶體中的 `uart_log` 並推播給 `/device`，尚未接上真實的 `pyserial` USB UART 輸出。
> - `Nano2_MosTest.ino` 目前支援固定頻率的呼吸模式（`b` / `s`），尚無透過 UART 動態調整呼吸頻率的指令；現階段 `led` 先對應亮度（`0–255`）。

---

## 3. 快速啟動

```bash
pip install -r requirements.txt
uvicorn controller:app --host 127.0.0.1 --port 8000 --reload
```

開啟瀏覽器：
- 首頁導覽：http://127.0.0.1:8000/
- **Sender UI（發送端，含間隔設定、LED 滑桿 `0–1`、CO2 Toggle）**：http://127.0.0.1:8000/sender
- **Device UI（狀態監控頁，含 Relay、MP3、LED 亮度與 UART Log）**：http://127.0.0.1:8000/device

或使用命令列模擬上游發送：
```bash
python3 sender_cli.py --interval 2 --led 0.75 --co2
```

---

## 4. 未來如何過渡到真實硬體

```text
Mac Mini ──(區域網路 WebSocket)──▶ Raspberry Pi 4 ──(USB0 UART)──▶ Nano1 (Relay + DFPlayer)
                                                    └──(USB1 UART)──▶ Nano2 (MOS LED PWM)
```

### 4.1 角色替換對照

| 模擬元件 | 真實硬體 | 切換方式 |
|---|---|---|
| `/sender` 或 `sender_cli.py` | **Mac Mini** | 將 WebSocket 連線目標從 `ws://127.0.0.1:8000/ws/input` 改為 `ws://<Pi4_IP>:8000/ws/input`；並依真實展覽節奏（或倍速）送出 JSON |
| `controller.py` | **Raspberry Pi 4** | 直接部署於 Pi 4 上（`uvicorn controller:app --host 0.0.0.0 --port 8000`），保留既有的 FastAPI 與 `RuleEngine`，僅在輸出層加入 `pyserial` 傳送（可用環境變數切換 `MOCK` / `SERIAL` 模式） |
| `/device`（Node1 / Node2） | **Nano1 / Nano2** | 實體接上後，`/device` 仍可保留作為現場除錯與狀態監控儀表板 |

### 4.2 接上真實 Nano1 / Nano2 時的注意事項
1. **固定 USB 序列埠名稱**：避免重開機後 `/dev/ttyUSB0` 與 `/dev/ttyUSB1` 對調，建議用 Linux `udev` 規則依實體 USB 孔位綁定為 `/dev/nano1`、`/dev/nano2`（或在啟動時送 `status` / 自訂 `id?` 辨識）。
2. **Baud Rate 一致**：目前 `Nano1_RelayDFPlayer.ino` 與 `Nano2_MosTest.ino` 皆為 **`9600` baud**，指令結尾為 `\n`。
3. **Arduino Auto-Reset**：Pi 4 開啟 USB Serial 時 DTR 會讓 Nano 重啟約 1.5–2 秒，連線後需 `sleep(2)` 再送出第一筆指令。
4. **斷線容錯**：建議 Pi 4 收到最新排程 JSON 時先寫入本地檔案快取，並讓 Mac Mini 端具備 WebSocket 自動重連機制。
