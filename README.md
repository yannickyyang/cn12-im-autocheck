# CN12 Injection Molding: OPERA MES vs. SAP Volume Autocheck & Reconciliation Tool
# CN12 注塑车间：OPERA MES vs. SAP 连续批次产量自动核对工具

Automated batch-level production volume reconciliation, physical-conservation diagnostics, and three-tier traffic-light (`🟢 / 🟡 / 🔴`) alerting system for CN12 Focus Factory VI Injection Molding (`CNTBK*` work centers), comparing **OPERA MES** (`ProductionCount`) against **Snowflake SAP** (`STG_SAP_MATDOC` Movement `101 / 102` Goods Receipts).

面向 CN12 工厂注塑车间（Focus Factory VI，`CNTBK*` 产线）的连续批次产量自动核对、物理守恒诊断与红黄绿三级（`🟢 / 🟡 / 🔴`）预警工具，自动比对 **OPERA MES**（`ProductionCount` 脱模产量）与 **Snowflake SAP**（`STG_SAP_MATDOC` 移动类型 `101 / 102` 收货过账量）。

---

## 1. Background & Core Engineering Principles | 背景与核心工程原理

Comparing single-day MES orders against single-day SAP Goods Receipts creates severe false alarms on the shopfloor because:  
直接按“单日 MES 订单 vs. 单日 SAP 收货量”逐笔硬对，会在车间现场产生大量误报与漏报，原因在于以下三大物理与系统错位：

1. **Granularity Mismatch | 统计颗粒度错位**:  
   OPERA MES counts every demolded cycle (`Cavities × Shots`), whereas warehouse SAP Goods Receipts (`101`) occur only when a full pallet/tank (`15` or `30` cases) is scanned via Handling Unit (HU) barcode.  
   OPERA MES 按注塑机每一次开合模实时计件（`腔数 × 模数`），而仓库 SAP 收货（`101`）仅在整板/整罐装满（`15` 箱或 `30` 箱）并扫描 HU 条码时才整板入账。
2. **Midnight Open-Tank Handover | 跨零点交班半罐错位**:  
   At `24:00` daily order rollover, a partially filled tank at the machine keeps the previous day order's HU label. Night-shift output after `00:00` fills that tank and books the entire pallet into SAP on `D+1` under Day `D`'s order number.  
   每日 `24:00` 切日订单交接班时，机台正在接料的未满半罐仍插着前一日订单的 HU 标签；`00:00` 后夜班产出的产品将该罐补满后，整板货会在次日（`D+1`）扫入前一日（`D`）的订单名下。
3. **Snowflake Sync Latency | 数仓同步延迟**:  
   Curated SAP tables in Snowflake carry a `4–6 hour` batch ingestion lag.  
   Snowflake 中的 SAP 数仓表存在 `4 ~ 6 小时` 的批处理同步延迟。

To solve these physical constraints **without shopfloor label changes and without arbitrary magic percentage/case thresholds**, this tool enforces four core mechanisms:  
在不改变车间现场贴标习惯、且**不拍脑袋设定任何经验百分比或固定箱数阈值**的前提下，本工具通过以下四项核心机制实现账实精准对齐：

### 1.1 Iterative Backward Single-SKU Campaign Tracing | 单一货号连续批次自动回溯
- **Strict Single-SKU Reporting | 严格按单一货号成批**:  
  Orders are grouped strictly by `OPERA_LINE + OPERA_MATERIAL` (never merging different customer SKUs into one batch) and sorted by actual completion timestamp (`MES_END_DT`, with a 4-hour midnight rollover grace so `00:00–03:59` closures map to Production Day `D`).  
  严格按 `机台 (OPERA_LINE) + 单一物料号 (OPERA_MATERIAL)` 划分连续生产批次（绝不跨货号合批），并以精确到秒的真实关单时间 `MES_END_DT` 排序（内置 4 小时零点关单宽限期，将次日凌晨 `00:00–03:59` 关单的日订单自动归属至生产日 `D`）。
- **Auto-Extending Lookback | 动态分段回溯防截断**:  
  Dynamically traces backward in 15-day slices (up to 90 days) until every active production batch — and its adjacent same-mold context — terminates at a SKU changeover or an orderless shutdown day.  
  以 15 天为步长自动向前滚动回溯（上限 90 天），直至每一个在产主批次及其紧邻的同模校验批次完整追溯到换产起点或停机断档日。

### 1.2 Midnight Snapshot Alignment (`BUDAT <= Production Day`) | 零点过账快照对齐
- Executed at **`09:00 ~ 10:00 AM`** (after Snowflake's 4–6h lag has fully synced), partitioning `STG_SAP_MATDOC` by `BUDAT__POSTING_DATE <= Production Day D`.  
  每日上午 **`09:00 ~ 10:00`** 运行（此时 Snowflake 已完成前一日 24:00 前所有扫码记录的同步），在 SQL 层按过账日期 `BUDAT__POSTING_DATE <= 核对生产日 D` 切分零点快照。
- Automatically strips post-midnight (`D+1`) night-shift handover tank scans from inflating Day `D`'s SAP total (preventing night-shift scans from masking daytime lost pallets), while seamlessly rolling them into the next day's check.  
  自动剥离次日凌晨（`D+1`）夜班交班罐对当日 SAP 收货量的虚增（防止夜班交班罐掩盖白班漏扫整板），并在次日核对时随过账日推进自动滚入总账。

### 1.3 Packaging Conversion (`IM_Master Data -> Product List`) | 包装规格自动换算
- `Pieces per Case (每箱件数)` = `Third Packaging × Secondary Packaging`
- `1-Pallet Capacity (每板箱数 P)` = `Primary Packaging` (`15` or `30` cases / `15` 或 `30` 箱)

### 1.4 Zero-Magic-Threshold Three-Tier Decision Matrix (`🟢 / 🟡 / 🔴`) | 零魔法阈值红黄绿三级判定矩阵
Let $\Delta = \text{MES Cumulative Cases} - \text{SAP Net Cumulative Cases (BUDAT} \le D\text{)}$:  
记 $\Delta = \text{MES 批次累计箱数} - \text{SAP 截至核对日 24:00 累计净收货箱数 (BUDAT} \le D\text{)}$：

| Tier / 等级 | Status Label / 状态标签 | Physical & Mathematical Rule / 物理守恒与数学判定准则 | Email Alert / 邮件报警 |
| :--- | :--- | :--- | :---: |
| **🟢 GREEN** | `🟢 正常 (1板容差内)` | $0 \le \Delta \le P$ (normal unshipped partial tank at `24:00`), or verified cross-midnight delayed forklift scan (`SAP_AFTER_CUTOFF >= 2P` with total residual inside `[-P, P]`).<br>$0 \le \Delta \le P$（24:00 机台正常未满板交班尾数）；或经验证属于跨零点延迟扫码（零点后补扫 $\ge 2P$ 且总净尾数落在 $[-P, P]$ 内）。 | No / 否 |
| **🟡 YELLOW** | `🟡 警示: 同模切单时间差` | Adjacent non-stop customer SKU switch on the same normalized `MOLD_FAMILY` (`IS_CONTEXT_ORDER = True`): opposite-sign neighbor surplus/deficit proves mass conservation across the changeover boundary, or mid-shift order close (`04:00–23:29`) with replacement order still running.<br>同模具族（`MOLD_FAMILY`）不停机切换客户货号时，自动挂载相邻上下文批次（`IS_CONTEXT_ORDER = True`）联立校验：相邻批次存在反向盈亏且合并总脱模量与收货量守恒；或班中（`04:00–23:29`）提前关单换产且接产新单尚在运行。 | Advisory Only / 仅界面与报表提示 |
| **🟡 YELLOW** | `🟡 警示: 计模不满箱微差` | Uninterrupted multi-day run (close gap $\le 28\text{h}$) where active cavity $C \in [12, 144]$ (inferred via order `OPERA_QTY` GCD) does not evenly divide `PCS_PER_CASE` ($S \bmod C > 0$), and integer floor-shot indexing ($\lfloor S/C \rfloor \times C$) restores machine residual into $[0, P]$.<br>连续多日无故障断档运行（关单间隔 $\le 28\text{h}$），当前运行腔数 $C \in [12, 144]$（由订单产量最大公约数推算）无法整除标准箱件数（$S \bmod C > 0$），按整数计模下界 $\lfloor S/C \rfloor \times C$ 还原后机台净尾数落回 $[0, P]$。 | Advisory Only / 仅界面与报表提示 |
| **🟡 YELLOW** | `🟡 警示: 含SAP冲销扣账` | $\Delta > P$ with Movement `102` reversals (`SAP_REV_QTY > 0`), where restoring `102` deductions back to Gross `101` receipts places residual strictly inside $[0, P]$.<br>净收货口径下 $\Delta > P$，但批次内存在 `102` 冲销扣账（`SAP_REV_QTY > 0`），且将冲销额还原回 `101` 毛收货后机台尾数严格落回 $[0, P]$ 正常范围。 | Advisory Only / 仅界面与报表提示 |
| **🟡 YELLOW** | `🟡 警示: 主数据缺失` | New SKU missing from `Product List` or placeholder `1×1×1` packaging specification.<br>新物料未在 `Product List` 中维护或仍为 `1×1×1` 占位规格。 | Advisory Only / 仅界面与报表提示 |
| **🔴 RED** | `🔴 异常: SAP收货 > MES产出` | $\Delta < 0$ failing both same-mold conservation and integer-shot underfill bounds (e.g., duplicate/mislabeled HU pallet scan, post-repair unlogged MES startup, or MES counter outage).<br>$\Delta < 0$ 且未通过同模切单守恒与整数计模下界校验（如整板重扫/贴错 HU 标、修机复产漏挂 MES 订单、MES 断线漏计模数）。 | **Yes / 触发** |
| **🔴 RED** | `🔴 异常: 未收货超1板` | $\Delta > P$ failing delayed-scan, order-switch, and `102`-reversal checks (e.g., unrecorded crushing/jam scrap in MES, unbooked repack replenishment, QA-held pallets, or missed GR scan).<br>$\Delta > P$ 且排除跨零点延迟扫码、同模切单与 `102` 冲销因素（如制程破碎/卡盖报废未核减 MES、抽箱重包补货未扫新 HU、质检整板扣留或仓库漏扫码）。 | **Yes / 触发** |
| **🔴 RED** | `🔴 异常: 订单未同步SAP / 物料不一致` | Completed MES order missing in Snowflake SAP `AUFK/AFPO`, or SKU mismatch between MES and SAP.<br>MES 已完工订单在 SAP `AUFK/AFPO` 中缺失，或两边订单物料号不一致。 | **Yes / 触发** |

---

## 2. Project Structure | 项目目录结构

```text
cn12-im-autocheck/
├── app.py                         # Zero-parameter Streamlit web UI | 面向计划员/OE的零参数可视化看板
├── cli.py                         # Headless CLI runner | 命令行批处理入口 (--date YYYY-MM-DD --send-email)
├── setup_env.bat                  # One-click Windows .venv installer | Windows 虚拟环境一键安装脚本
├── run_ui.bat                     # Double-click desktop UI launcher | 桌面双击启动网页看板脚本
├── config/
│   └── settings.json              # OPERA SSRS, Snowflake, master data & SMTP config | 系统连接与邮件配置
├── data/
│   └── IM_Master_Data_Product_List.csv  # Packaging & Product Type master | 包装与模具族主数据 (支持拖入 xlsx 热更新)
├── output/                        # Generated 4-sheet styled Excel audit workbooks | 自动生成的 4 页签 Excel 核对报告
└── src/
    ├── config_loader.py           # JSON + .env config loader | 配置文件与环境变量加载器
    ├── master_data.py             # Packaging parser & MOLD_FAMILY normalizer | 包装换算与物理模具族归一化
    ├── extractors/
    │   ├── opera_client.py        # Iterative SSRS CSV extractor (Windows SSPI) | OPERA 分段自动回溯拉取器
    │   └── sap_client.py          # Snowflake MATDOC 101/102 midnight extractor | Snowflake SAP 零点切面提取器
    ├── reconciler.py              # Single-SKU campaign & conservation engine | 单品批次追踪与物理守恒核对引擎
    ├── excel_reporter.py          # 4-tab styled openpyxl workbook builder | 4 页签带图表 Excel 审计报告生成器
    └── notifier.py                # HTML alert email builder & SMTP sender | HTML 预警邮件渲染与内网 SMTP 发送器
```

---

## 3. Quick Start | 快速上手指南

### 3.1 Graphical Web UI (Recommended Daily Workflow at 09:00–10:00 AM) | 网页可视化界面（推荐每日 09:00–10:00 运行）
1. **First-time setup | 首次部署**:  
   Double-click **`setup_env.bat`** to create `.venv` and install dependencies.  
   双击运行 **`setup_env.bat`**，自动创建 `.venv` 虚拟环境并安装依赖包。
2. **Daily execution | 日常启动**:  
   Double-click **`run_ui.bat`** (you can send a shortcut to the Windows Desktop).  
   双击 **`run_ui.bat`**（可右键发送快捷方式到桌面）。
3. **In the browser window | 浏览器操作流程**:
   - Click **🚀 一键核对昨日生产批次** (complete Snowflake browser SSO if prompted).  
     点击 **🚀 一键核对昨日生产批次**（首次连接会自动弹出浏览器完成 Snowflake SSO 单点登录）。
   - Inspect **`🔴 异常预警批次`** (actionable discrepancies) and **`🟡 黄灯切单提示`** (advisory operational notices).  
     查看 **`🔴 异常预警批次`**（需现场跟进闭环的真异常）与 **`🟡 黄灯切单提示`**（切单时间差、计模不满箱或冲销提示）。
   - Download the 4-sheet Excel audit workbook or click **📨 一键发送异常提醒邮件** to notify stakeholders of Red alarms.  
     点击下载含总览图表的 4 页签 Excel 报告，或点击 **📨 一键发送异常提醒邮件** 发送红灯预警。
   - To update packaging specs when a new SKU launches, drag and drop the latest **`IM_Master Data.xlsx`** directly into the left sidebar.  
     有新产品上线时，直接将最新的 **`IM_Master Data.xlsx`** 拖入页面左侧栏即可热更新包装规格。

### 3.2 Command-Line / Scheduled Execution | 命令行与定时任务运行
```powershell
# Run check for yesterday's production day and export Excel report only
# 核对昨日生产日批次并仅在 output/ 目录生成 Excel 报告（不发邮件）
.venv\Scripts\python.exe cli.py

# Audit a specific historical production date
# 补查或复核指定的历史生产日
.venv\Scripts\python.exe cli.py --date 2026-12-15

# Run check and automatically send SMTP alert email when Red alarms exist
# 执行核对，并在发现红灯异常批次时自动通过内网 SMTP 发送预警邮件
.venv\Scripts\python.exe cli.py --send-email
```

---

## 4. Technical Document | 技术设计文档

Please review the full technical specification and operational discrepancy taxonomy here / 完整系统架构、物理守恒模型及车间差异分类说明请查阅：  
https://docs.google.com/document/d/1lEbpn8-Dtuv0paFJWPoa87oERFz_HtmfuZphIhNFtN8/edit?usp=sharing
