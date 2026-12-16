# CN12 Injection Molding: OPERA MES vs. SAP Campaign Reconciliation Tool

Automated campaign-level production volume reconciliation, physical-conservation diagnostics, and three-tier traffic-light (`🟢 / 🟡 / 🔴`) alerting system for CN12 Focus Factory VI Injection Molding (`CNTBK*` work centers), comparing **OPERA MES** (`ProductionCount`) against **Snowflake SAP** (`STG_SAP_MATDOC` Movement `101 / 102` Goods Receipts).

---

## 1. Background & Core Engineering Principles

Comparing single-day MES orders against single-day SAP Goods Receipts creates severe false alarms on the shopfloor because:
1. **Granularity Mismatch**: OPERA MES counts every demolded cycle (`Cavities × Shots`), whereas warehouse SAP Goods Receipts (`101`) occur only when a full pallet/tank (`15`, `16`, `20`, or `30` cases) is scanned via Handling Unit (HU) barcode.
2. **Midnight Open-Tank Handover**: At `24:00` daily order rollover, a partially filled tank at the machine keeps the previous day order's HU label. Night-shift output after `00:00` fills that tank and books the entire pallet into SAP on `D+1` under Day `D`'s order number.
3. **Snowflake Sync Latency**: Curated SAP tables in Snowflake carry a `4–6 hour` batch ingestion lag.

To solve these physical constraints **without shopfloor label changes and without arbitrary magic percentage/case thresholds**, this tool enforces four core mechanisms:

### 1.1 Iterative Backward Single-SKU Campaign Tracing
- **Strict Single-SKU Reporting**: Orders are grouped strictly by `OPERA_LINE + OPERA_MATERIAL` (never merging different customer SKUs into one campaign) and sorted by actual completion timestamp (`MES_END_DT`, with a 4-hour midnight rollover grace so `00:00–03:59` closures map to Production Day `D`).
- **Auto-Extending Lookback**: Dynamically traces backward in 15-day slices (up to 90 days) until every active campaign — and its adjacent same-mold context campaign — terminates at a SKU changeover or an orderless shutdown day.

### 1.2 Midnight Snapshot Alignment (`BUDAT <= Production Day`)
- Executed at **`09:00 ~ 10:00 AM`** (after Snowflake's 4–6h lag has fully synced), partitioning `STG_SAP_MATDOC` by `BUDAT__POSTING_DATE <= Production Day D`.
- Automatically strips post-midnight (`D+1`) night-shift handover tank scans from inflating Day `D`'s SAP total (preventing night-shift scans from masking daytime lost pallets), while seamlessly rolling them into the next day's check.

### 1.3 Packaging Conversion (`IM_Master Data -> Product List`)
- `Pieces per Case (每箱件数)` = `Third Packaging × Secondary Packaging`
- `1-Pallet Capacity (每板箱数 P)` = `Primary Packaging` (`15`, `16`, `20`, or `30` cases)

### 1.4 Zero-Magic-Threshold Three-Tier Decision Matrix (`🟢 / 🟡 / 🔴`)
Let $\Delta = \text{MES Cumulative Cases} - \text{SAP Net Cumulative Cases (BUDAT} \le D\text{)}$:

| Tier | Status Label | Physical / Mathematical Rule | Email Alert |
| :--- | :--- | :--- | :---: |
| **🟢 GREEN** | `🟢 正常 (1板容差内)` | $0 \le \Delta \le P$ (normal unshipped partial tank at `24:00`), or verified cross-midnight delayed forklift scan (`SAP_AFTER_CUTOFF >= 2P` with total residual inside `[-P, P]`). | No |
| **🟡 YELLOW** | `🟡 警示: 同模切单时间差` | Adjacent non-stop customer SKU switch on the same normalized `MOLD_FAMILY` (`IS_CONTEXT_ORDER = True`): opposite-sign neighbor surplus/deficit proves mass conservation across the changeover boundary, or mid-shift order close (`04:00–23:29`) with replacement order still running. | Advisory Only |
| **🟡 YELLOW** | `🟡 警示: 计模不满箱微差` | Uninterrupted multi-day run (close gap $\le 28\text{h}$) where active cavity $C \in [12, 144]$ (inferred via order `OPERA_QTY` GCD) does not evenly divide `PCS_PER_CASE` ($S \bmod C > 0$), and integer floor-shot indexing ($\lfloor S/C \rfloor \times C$) restores machine residual into $[0, P]$. | Advisory Only |
| **🟡 YELLOW** | `🟡 警示: 含SAP冲销扣账` | $\Delta > P$ with Movement `102` reversals (`SAP_REV_QTY > 0`), where restoring `102` deductions back to Gross `101` receipts places residual strictly inside $[0, P]$. | Advisory Only |
| **🟡 YELLOW** | `🟡 警示: 主数据缺失` | New SKU missing from `Product List` or placeholder `1×1×1` packaging specification. | Advisory Only |
| **🔴 RED** | `🔴 异常: SAP收货 > MES产出` | $\Delta < 0$ failing both same-mold conservation and integer-shot underfill bounds (e.g., duplicate/mislabeled HU pallet scan, post-repair unlogged MES startup, or MES counter outage). | **Yes** |
| **🔴 RED** | `🔴 异常: 未收货超1板` | $\Delta > P$ failing delayed-scan, order-switch, and `102`-reversal checks (e.g., unrecorded crushing/jam scrap in MES, unbooked repack replenishment, QA-held pallets, or missed GR scan). | **Yes** |
| **🔴 RED** | `🔴 异常: 订单未同步SAP / 物料不一致` | Completed MES order missing in Snowflake SAP `AUFK/AFPO`, or SKU mismatch between MES and SAP. | **Yes** |

---

## 2. Project Structure

```text
cn12-im-autocheck/
├── app.py                         # Zero-parameter Streamlit web dashboard for Planners / OE Assistants
├── cli.py                         # Headless CLI runner (--date YYYY-MM-DD --send-email)
├── setup_env.bat                  # One-click Windows virtual environment (.venv) installer
├── run_ui.bat                     # Double-click desktop launcher for Streamlit web UI
├── config/
│   └── settings.json              # OPERA SSRS, Snowflake SC_CUR, master data & SMTP configuration
├── data/
│   └── IM_Master_Data_Product_List.csv  # Packaging & Product Type master (or drop IM_Master Data.xlsx here)
├── output/                        # Generated 4-sheet styled Excel audit workbooks (.xlsx)
└── src/
    ├── config_loader.py           # JSON + .env environment variable loader
    ├── master_data.py             # Packaging spec parser & MOLD_FAMILY normalizer
    ├── extractors/
    │   ├── opera_client.py        # Iterative SSRS CSV extractor (Windows SSPI, filters 0-qty dummy orders)
    │   └── sap_client.py          # Snowflake MATDOC 101/102 extractor partitioned by BUDAT <= cutoff_date
    ├── reconciler.py              # Single-SKU campaign engine + IS_CONTEXT_ORDER conservation validators
    ├── excel_reporter.py          # 4-tab styled openpyxl workbook builder with KPI dashboard & chart
    └── notifier.py                # HTML alert email builder & internal SMTP sender
```

---

## 3. Quick Start

### 3.1 Graphical Web UI (Recommended Daily Workflow at 09:00–10:00 AM)
1. **First-time setup**: Double-click **`setup_env.bat`** to create `.venv` and install dependencies.
2. **Daily execution**: Double-click **`run_ui.bat`** (you can send a shortcut to the Windows Desktop).
3. In the browser window:
   - Click **🚀 一键核对昨日生产批次** (complete Snowflake browser SSO if prompted).
   - Inspect **`🔴 异常预警批次`** (actionable discrepancies) and **`🟡 黄灯切单提示`** (advisory operational notices).
   - Download the 4-sheet Excel audit workbook or click **📨 一键发送异常提醒邮件** to notify stakeholders of Red alarms.
   - To update packaging specs when a new SKU launches, drag and drop the latest **`IM_Master Data.xlsx`** directly into the left sidebar.

### 3.2 Command-Line / Scheduled Execution
```powershell
# Run check for yesterday's production day and export Excel report only
.venv\Scripts\python.exe cli.py

# Audit a specific historical production date
.venv\Scripts\python.exe cli.py --date 2026-12-15

# Run check and automatically send SMTP alert email when Red alarms exist
.venv\Scripts\python.exe cli.py --send-email
```

## 4. Technical Document
Please review: https://docs.google.com/document/d/1lEbpn8-Dtuv0paFJWPoa87oERFz_HtmfuZphIhNFtN8/edit?usp=sharing