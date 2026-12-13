import shutil
from datetime import datetime, timedelta, time
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from src.config_loader import load_settings, save_settings, PROJECT_ROOT
from src.master_data import load_product_packaging_specs
from src.extractors.opera_client import fetch_opera_completed_orders, parse_opera_orders_df
from src.extractors.sap_client import fetch_sap_gr_for_orders, standardize_sap_df
from src.reconciler import identify_active_campaigns, reconcile_campaigns
from src.excel_reporter import export_reconciliation_excel
from src.notifier import build_alert_email_html, send_email_smtp

st.set_page_config(
    page_title="CN12 注塑 MES vs SAP 产量核对助手",
    page_icon="🏭",
    layout="wide",
)

# Custom clean UI styling
st.markdown("""
<style>
    .block-container { padding-top: 1.5rem; padding-bottom: 2rem; }
    div[data-testid="stMetric"] {
        background-color: #f8fafc;
        border: 1px solid #e2e8f0;
        border-radius: 10px;
        padding: 14px 18px;
    }
</style>
""", unsafe_allow_html=True)

cfg = load_settings()
rec_cfg = cfg["reconciliation"]

st.title("🏭 CN12 注塑车间 OPERA vs SAP 连续批次产量核对助手")
st.caption("自动往前追溯同机台、同产品连续生产的整批订单，换算箱数并按【0 ≤ MES箱数 - SAP箱数 ≤ 1板】智能判定交接尾数与异常。")

# ==============================================================================
# Sidebar: Simple Controls for Planner / OE Assistant
# ==============================================================================
with st.sidebar:
    st.header("⚙️ 1. 核对日期与规则")
    default_date = (datetime.now() - timedelta(days=1)).date()
    date_range = st.date_input(
        "选择核对完结日期（默认昨天）",
        value=(default_date, default_date),
        help="系统会找出在此日期内完结（Complete）的产品，并自动往前追溯该机台这一批连续生产的全部历史订单。",
    )

    lookback_days = st.slider(
        "向前追溯历史天数",
        min_value=7,
        max_value=60,
        value=int(rec_cfg.get("lookback_days", 30)),
        help="用于跨天/跨周查找同一批次最早开始的订单，默认 30 天即可覆盖绝大多数连续生产批次。",
    )

    max_gap_hours = st.number_input(
        "同品停机分批间隔 (小时)",
        min_value=12,
        max_value=336,
        value=int(rec_cfg.get("max_gap_hours", rec_cfg.get("max_campaign_gap_hours", 72))),
        step=12,
        help="若同一机台生产同一物料中间停机超过该小时数，则视为前后两个独立批次。",
    )

    st.divider()
    st.header("📦 2. 包装主数据 (Product List)")
    uploaded_master = st.file_uploader(
        "上传最新 IM_Master Data.xlsx（可选）",
        type=["xlsx", "xls", "csv"],
        help="当有新产品上线时，直接把最新的 IM_Master Data.xlsx 拖入此处即可永久更新包装规格。",
    )
    if uploaded_master is not None:
        save_ext = ".xlsx" if uploaded_master.name.lower().endswith((".xlsx", ".xls")) else ".csv"
        target_master_path = PROJECT_ROOT / (rec_cfg["master_data_xlsx"] if save_ext == ".xlsx" else rec_cfg["master_data_csv"])
        target_master_path.parent.mkdir(parents=True, exist_ok=True)
        with open(target_master_path, "wb") as f:
            f.write(uploaded_master.getbuffer())
        st.success(f"已更新包装主数据：{uploaded_master.name}")

    try:
        df_specs = load_product_packaging_specs(cfg)
        valid_cnt = int(df_specs["SPEC_VALID"].sum())
        st.info(f"当前已加载 **{len(df_specs)}** 个物料规格（有效规格 **{valid_cnt}** 个）")
    except Exception as e:
        df_specs = pd.DataFrame()
        st.error(f"主数据读取失败：{e}")

    st.divider()
    st.header("📧 3. 提醒邮件收件人")
    default_recipients_str = "\n".join(cfg["email"].get("recipients", []))
    recipients_input = st.text_area(
        "收件人邮箱（每行一个）",
        value=default_recipients_str,
        height=100,
    )
    if st.button("💾 保存收件人设置", use_container_width=True):
        new_list = [line.strip() for line in recipients_input.replace(",", "\n").splitlines() if line.strip()]
        cfg["email"]["recipients"] = new_list
        save_settings(cfg)
        st.toast("收件人列表已保存！", icon="✅")

    st.divider()
    data_mode = st.radio(
        "数据源模式",
        options=["🌐 实时连接系统 (OPERA + Snowflake)", "📂 上传本地导出 CSV 核对"],
        index=0,
    )

# Resolve selected date window
if isinstance(date_range, (tuple, list)):
    d_start = date_range[0]
    d_end = date_range[1] if len(date_range) > 1 else date_range[0]
else:
    d_start = d_end = date_range

target_start_dt = datetime.combine(d_start, time(0, 0, 0))
target_end_dt = datetime.combine(d_end, time(23, 59, 59))
history_start_dt = target_start_dt - timedelta(days=lookback_days)
check_date_label = f"{d_start:%Y-%m-%d}" if d_start == d_end else f"{d_start:%Y-%m-%d}_to_{d_end:%Y-%m-%d}"

# Optional local CSV uploaders if offline mode selected
local_opera_file, local_sap_file = None, None
if data_mode.startswith("📂"):
    c_u1, c_u2 = st.columns(2)
    with c_u1:
        local_opera_file = st.file_uploader("上传 OPERA Production Orders CSV", type=["csv"])
    with c_u2:
        local_sap_file = st.file_uploader("上传 SAP GR CSV", type=["csv"])

# ==============================================================================
# Primary Action: One-Click Run Reconciliation
# ==============================================================================
run_clicked = st.button(
    f"🚀 一键执行批次产量核对（基准日期：{check_date_label}）",
    type="primary",
    use_container_width=True,
)

if run_clicked:
    if df_specs.empty:
        st.error("请先在左侧上传有效的 IM_Master Data.xlsx！")
    else:
        with st.status("正在执行跨系统批次产量核对，请稍候...", expanded=True) as status_box:
            try:
                if data_mode.startswith("🌐"):
                    st.write(f"1️⃣ 正在从 OPERA MES 拉取 {history_start_dt:%Y-%m-%d} 至 {target_end_dt:%Y-%m-%d} 的注塑完工订单...")
                    df_opera_hist = fetch_opera_completed_orders(history_start_dt, target_end_dt, cfg)
                else:
                    if not local_opera_file or not local_sap_file:
                        raise ValueError("请先上传本地 OPERA CSV 和 SAP CSV 文件。")
                    st.write("1️⃣ 正在解析本地上传的 OPERA 订单文件...")
                    df_opera_hist = parse_opera_orders_df(pd.read_csv(local_opera_file), target_end_dt=None)

                st.write("2️⃣ 正在按【同机台 + 同物料连续生产】往前追溯合并批次...")
                df_active = identify_active_campaigns(
                    df_opera_hist,
                    target_start_dt,
                    target_end_dt,
                    max_gap_hours=float(max_gap_hours),
                )

                if df_active.empty:
                    status_box.update(label="未查询到完结订单", state="error")
                    st.warning(f"在 {check_date_label} 期间未找到状态为 Complete 的 CNTBK* 注塑订单。")
                    st.stop()

                if data_mode.startswith("🌐"):
                    st.write(
                        f"3️⃣ 已锁定 {df_active['CAMPAIGN_ID'].nunique()} 个连续批次（共 {len(df_active)} 笔关联订单），"
                        "正在连接 Snowflake 查询 SAP 累计收货（若弹出浏览器请完成 SSO 登录）..."
                    )
                    df_sap = fetch_sap_gr_for_orders(df_active["ORDER_NUMBER"].tolist(), history_start_dt, cfg)
                else:
                    st.write("3️⃣ 正在解析本地上传的 SAP 收货文件...")
                    df_sap = standardize_sap_df(pd.read_csv(local_sap_file))

                st.write("4️⃣ 正在换算箱数、对比 1 板容差并生成 Excel 审计报告...")
                df_campaigns, df_details = reconcile_campaigns(
                    df_active,
                    df_sap,
                    df_specs,
                    check_date_label=check_date_label,
                    float_tol=float(rec_cfg.get("float_tolerance_cases", 0.01)),
                )

                excel_path = PROJECT_ROOT / "output" / f"CN12_IM_Campaign_Check_{check_date_label}.xlsx"
                export_reconciliation_excel(df_campaigns, df_details, excel_path)

                st.session_state["df_campaigns"] = df_campaigns
                st.session_state["df_details"] = df_details
                st.session_state["check_date_label"] = check_date_label
                st.session_state["excel_path"] = str(excel_path)
                status_box.update(label="✅ 核对完成！", state="complete", expanded=False)

            except Exception as exc:
                status_box.update(label="❌ 核对过程中发生错误", state="error")
                st.error(f"运行出错：{exc}")

# ==============================================================================
# Display Results Dashboard, Excel Download & One-Click Alert Email
# ==============================================================================
if "df_campaigns" in st.session_state:
    df_campaigns = st.session_state["df_campaigns"]
    df_details = st.session_state["df_details"]
    res_date = st.session_state["check_date_label"]
    excel_path = st.session_state["excel_path"]

    df_alarms = df_campaigns[df_campaigns["IS_ALARM"]]
    total_batches = len(df_campaigns)
    alarm_batches = len(df_alarms)
    normal_batches = total_batches - alarm_batches

    # KPI Row
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("核对产品连续批次数", f"{total_batches} 批")
    k2.metric("🟢 正常批次 (0 ≤ 差异 ≤ 1板)", f"{normal_batches} 批")
    k3.metric("🔴 异常预警批次", f"{alarm_batches} 批")
    k4.metric("追溯历史关联总订单数", f"{len(df_details)} 单")

    # Action Bar: Excel Download & Email Trigger
    act_col1, act_col2 = st.columns([1, 1])
    with act_col1:
        with open(excel_path, "rb") as f_xlsx:
            st.download_button(
                label=f"📥 下载 Excel 核对报告 ({res_date})",
                data=f_xlsx.read(),
                file_name=f"CN12_IM_Campaign_Check_{res_date}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )
    with act_col2:
        current_recipients = [line.strip() for line in recipients_input.replace(",", "\n").splitlines() if line.strip()]
        send_btn = st.button(
            f"📨 一键发送异常提醒邮件（共 {alarm_batches} 个异常批次）",
            disabled=(alarm_batches == 0),
            use_container_width=True,
        )
        if send_btn:
            try:
                subj, html_body = build_alert_email_html(df_campaigns, res_date)
                send_email_smtp(subj, html_body, current_recipients, cfg, attachment_path=excel_path)
                st.success(f"✅ 提醒邮件已成功发送至：{', '.join(current_recipients)}")
            except Exception as mail_err:
                st.error(f"邮件发送失败，请检查内网 SMTP 配置：{mail_err}")

    # Tabs for intuitive inspection
    tab_alarm, tab_all, tab_orders, tab_mail = st.tabs([
        f"🔴 异常预警批次 ({alarm_batches})",
        f"📊 全部批次汇总 ({total_batches})",
        f"🧾 逐单溯源明细 ({len(df_details)})",
        "✉️ 报警邮件预览",
    ])

    display_camp_cols = [
        "LINE", "MATERIAL_ID", "MATERIAL_DESC", "STATUS_LABEL",
        "MES_TOTAL_CASES", "SAP_TOTAL_CASES", "DELTA_CASES", "PALLET_LIMIT_CASES",
        "ORDER_COUNT", "TARGET_DAY_ORDERS", "ALL_CAMPAIGN_ORDERS",
        "BATCH_MES_START", "BATCH_MES_END", "SAP_LAST_POSTING_DATE", "DIAGNOSIS"
    ]
    camp_col_cfg = {
        "LINE": "机台",
        "MATERIAL_ID": "物料号",
        "MATERIAL_DESC": "产品描述",
        "STATUS_LABEL": "核对结论",
        "MES_TOTAL_CASES": st.column_config.NumberColumn("MES累计(箱)", format="%.2f"),
        "SAP_TOTAL_CASES": st.column_config.NumberColumn("SAP累计(箱)", format="%.2f"),
        "DELTA_CASES": st.column_config.NumberColumn("差异(箱)", format="%.2f"),
        "PALLET_LIMIT_CASES": st.column_config.NumberColumn("1板上限(箱)", format="%d"),
        "ORDER_COUNT": "订单数",
        "TARGET_DAY_ORDERS": "当日完结订单",
        "ALL_CAMPAIGN_ORDERS": "本批全部订单",
        "BATCH_MES_START": "批次开始时间",
        "BATCH_MES_END": "批次结束时间",
        "SAP_LAST_POSTING_DATE": "SAP末次过账日",
        "DIAGNOSIS": "排查诊断说明",
    }

    with tab_alarm:
        if df_alarms.empty:
            st.success("🎉 太棒了！本次核对的所有产品批次均在 1 板正常尾数容差范围内，无任何异常。")
        else:
            st.dataframe(
                df_alarms[display_camp_cols],
                column_config=camp_col_cfg,
                use_container_width=True,
                hide_index=True,
            )
            st.subheader("🔍 异常批次逐单展开核查")
            for _, a_row in df_alarms.iterrows():
                with st.expander(f"{a_row['STATUS_LABEL']} | {a_row['LINE']} - {a_row['MATERIAL_ID']} ({a_row['MATERIAL_DESC']}) — 差异: {a_row['DELTA_CASES']} 箱"):
                    st.caption(a_row["DIAGNOSIS"])
                    sub_orders = df_details[df_details["CAMPAIGN_ID"] == a_row["CAMPAIGN_ID"]]
                    st.dataframe(sub_orders, use_container_width=True, hide_index=True)

    with tab_all:
        st.dataframe(
            df_campaigns[display_camp_cols],
            column_config=camp_col_cfg,
            use_container_width=True,
            hide_index=True,
        )

    with tab_orders:
        filter_line = st.multiselect("按机台筛选", options=sorted(df_details["OPERA_LINE"].unique()))
        df_det_view = df_details[df_details["OPERA_LINE"].isin(filter_line)] if filter_line else df_details
        st.dataframe(df_det_view, use_container_width=True, hide_index=True)

    with tab_mail:
        if df_alarms.empty:
            st.info("当前无异常批次，无需触发预警邮件。")
        else:
            subj, html_preview = build_alert_email_html(df_campaigns, res_date)
            st.markdown(f"**邮件主题：** `{subj}`")
            components.html(html_preview, height=480, scrolling=True)
