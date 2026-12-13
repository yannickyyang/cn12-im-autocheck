# CN12 Injection Molding: OPERA MES vs. SAP Campaign Reconciliation Tool

Automated batch/campaign-level production volume reconciliation and email alerting system for CN12 Injection Molding (`CNTBK*` lines), comparing **OPERA MES** (`ProductionCount`) against **Snowflake SAP** (`MATDOC` 101/102 Goods Receipts).

## 1. Core Business Logic (Campaign Roll-Up & 1-Pallet Tolerance)

Single-day order comparisons produce false alarms because MES counts every demolded shot (`Cavities × Shots`), whereas warehouse SAP Goods Receipts (`101`) only occur when a full pallet leaves the shopfloor. Partial pallets roll over across shift and order handovers within the same production campaign.

1. **Backward Campaign Tracing**:
   - Anchors on orders completed (`State = 4`) on the selected check date (default: Yesterday, ensuring ≥ 8 hours buffer for Snowflake's 4–6h sync lag).
   - Looks back 30 days on each `CNTBK*` line and groups contiguous orders of the **same `MATERIAL_ID`** (split on SKU changeover or idle gap > 72 hours) into a **Production Campaign**.
2. **Packaging Conversion (`IM_Master Data -> Product List`)**:
   - `Pieces per Case (每箱件数)` = `Third Packaging × Secondary Packaging`
   - `1-Pallet Limit (每板箱数)` = `Primary Packaging` (e.g., 15, 16, 20, or 30 cases)
3. **Comparison Judgment**:
   - Let $\Delta_{\text{cases}} = \text{MES Cumulative Cases} - \text{SAP Cumulative Cases}$:
     - **🟢 NORMAL**: $0 \le \Delta_{\text{cases}} \le \text{Primary Packaging}$ (Normal partial-pallet handover residual)
     - **🔴 ALARM (SAP > MES)**: $\Delta_{\text{cases}} < 0$ (Potential wrong pallet label, cross-order GR, or MES counter drop)
     - **🔴 ALARM (Over 1 Pallet)**: $\Delta_{\text{cases}} > \text{Primary Packaging}$ (Potential missed SAP GR scan, quality hold, or unrecorded scrap)
     - **🟡 ALARM (Master Data)**: New SKU missing from `Product List` or placeholder `1×1×1` packaging spec

## 2. Project Structure

```text
cn12-im-autocheck/
├── app.py                         # Streamlit graphical web UI for Planner / OE Assistant
├── cli.py                         # Headless CLI runner for Windows Task Scheduler (8:00 AM)
├── setup_env.bat                  # One-click first-time environment installer (Windows)
├── run_ui.bat                     # Double-click desktop launcher for non-IT users
├── config/
│   └── settings.json              # SSRS, Snowflake, lookback & email settings
├── data/
│   └── IM_Master_Data_Product_List.csv  # Packaging specs (or drop 'IM_Master Data.xlsx' here)
├── output/                        # Multi-sheet styled Excel audit workbooks
└── src/
    ├── config_loader.py           # JSON + .env configuration management
    ├── master_data.py             # Reads 'Product List' from .xlsx or .csv
    ├── extractors/
    │   ├── opera_client.py        # SSRS REST API extractor (strictly locks ProductionCount)
    │   └── sap_client.py          # Snowflake SC_CUR AUFK/AFPO/DIM_ORDER_WORK_CENTER/MATDOC
    ├── reconciler.py              # Contiguous campaign grouper & 1-pallet tolerance engine
    ├── excel_reporter.py          # Styled 3-sheet openpyxl audit report generator
    └── notifier.py                # HTML alert builder & internal SMTP sender
```

## 3. Quick Start

### For Shopfloor Planner / OE Assistant (Graphical Interface)
1. First time only: double-click **`setup_env.bat`**.
2. Daily use: double-click **`run_ui.bat`** (you can right-click -> *Send to Desktop (create shortcut)*).
3. In the browser page:
   - Click **🚀 一键执行批次产量核对** (complete Snowflake SSO in the browser tab if prompted).
   - Review highlighted red alarms, download the styled Excel workbook, or click **📨 一键发送异常提醒邮件**.

### For Future Unattended Automation (Windows Task Scheduler)
```bash
python cli.py --send-email
```
