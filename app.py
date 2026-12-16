from datetime import datetime, timedelta, time
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from src.config_loader import load_settings, save_settings, PROJECT_ROOT
from src.master_data import load_product_packaging_specs
from src.extractors.opera_client import fetch_opera_campaigns_auto, parse_opera_orders_df
from src.extractors.sap_client import fetch_sap_gr_for_orders, standardize_sap_df
from src.reconciler import identify_active_campaigns, reconcile_campaigns
from src.excel_reporter import export_reconciliation_excel
from src.notifier import build_alert_email_html, send_email_smtp

st.set_page_config(
    page_title="CN12 注塑 MES vs SAP 产量核对助手",
    page_icon="🏭",
    layout="wide",
)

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
st.caption("建议每日 09:00 ~ 10:00 运行：自动往前追溯同机台同货号完整批次，并以【SAP 过账日期 ≤ 核对生产日 24:00】对齐 MES 零点关单快照，自动剥离次日夜班交班罐。")

default_prod_date = (datetime.now() - timedelta(days=1)).date()

with st.sidebar:
    st.header("📅 1. 核对生产日")
    use_custom_date = st.checkbox(
        "🔍 补查 / 复核历史某一天",
        value=False,
        help="日常核对无需勾选，系统默认核对昨天生产日（含今晨 00:00~04:00 关单的 MES 日订单，并以昨日 24:00 为 SAP 过账截止切面）。",
    )
    if use_custom_date:
        target_prod_date = st.date_input(
            "选择要补查的生产日（单日）",
            value=default_prod_date,
            max_value=datetime.now().date(),
        )
    else:
        target_prod_date = default_prod_date
        st.success(
            f"当前默认核对生产日：**{target_prod_date:%Y-%m-%d}**\n\n"
            "• MES：自动包含次日凌晨关单的日订单\n"
            f"• SAP：按过账日 `≤ {target_prod_date:%Y-%m-%d}` 对齐零点快照"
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

# Production Day D MES close window: (D 04:00:00, D+1 04:00:00]
target_start_dt = datetime.combine(target_prod_date, time(4, 0, 0))
target_end_dt = datetime.combine(target_prod_date + timedelta(days=1), time(4, 0, 0))
check_date_label = f"{target_prod_date:%Y-%m-%d}"

local_opera_file, local_sap_file = None, None
if data_mode.startswith("📂"):
    c_u1, c_u2 = st.columns(2)
    with c_u1:
        local_opera_file = st.file_uploader("上传 OPERA Production Orders CSV", type=["csv"])
    with c_u2:
        local_sap_file = st.file_uploader("上传 SAP GR CSV", type=["csv"])

btn_title = (
    f"🚀 一键核对历史生产日批次（生产日：{check_date_label}）"
    if use_custom_date
    else f"🚀 一键核对昨日生产批次（生产日：{check_date_label} | 零点快照对齐）"
)
run_clicked = st.button(btn_title, type="primary", use_container_width=True)

if run_clicked:
    if df_specs.empty:
        st.error("请先在左侧上传有效的 IM_Master Data.xlsx！")
    else:
        with st.status("正在全自动追溯批次并对齐零点快照核对产量，请稍候...", expanded=True) as status_box:
            try:
                if data_mode.startswith("🌐"):
                    df_opera_hist, earliest_dt = fetch_opera_campaigns_auto(
                        target_start_dt,
                        target_end_dt,
                        cfg,
                        df_specs=df_specs,
                        progress_cb=st.write,
                    )
                else:
                    if not local_opera_file or not local_sap_file:
                        raise ValueError("请先上传本地 OPERA CSV 和 SAP CSV 文件。")
                    st.write("正在解析本地上传的 OPERA 订单文件...")
                    df_opera_hist = parse_opera_orders_df(pd.read_csv(local_opera_file), target_end_dt=target_end_dt)
                    earliest_dt = target_start_dt - timedelta(days=30)

                st.write("正在按【同机台 + 同一货号连续无断档】自动识别完整生产批次...")
                df_active = identify_active_campaigns(df_opera_hist, target_start_dt, target_end_dt, df_specs=df_specs)

                if df_active.empty:
                    status_box.update(label="未查询到完结订单", state="error")
                    st.warning(f"在生产日 {check_date_label}（MES 关单窗口 {target_start_dt:%m-%d %H:%M} ~ {target_end_dt:%m-%d %H:%M}）未找到已关闭的 CNTBK* 注塑订单。")
                    st.stop()

                # 把主批次和辅助校验订单分开统计
                primary_cnt = df_active.loc[~df_active["IS_CONTEXT_ORDER"], "CAMPAIGN_ID"].nunique()
                ctx_cnt = int(df_active["IS_CONTEXT_ORDER"].sum())

                if data_mode.startswith("🌐"):
                    st.write(
                        f"已自动锁定 {primary_cnt} 个完整批次（另挂载 {ctx_cnt} 笔相邻同模上下文订单校验切单），"
                        f"正在连接 Snowflake 查询截至 {check_date_label} 24:00 过账的 SAP 累计收货..."
                    )
                    df_sap = fetch_sap_gr_for_orders(
                        df_active["ORDER_NUMBER"].tolist(),
                        earliest_dt,
                        cutoff_date_str=check_date_label,
                        cfg=cfg,
                    )
                else:
                    st.write("正在解析本地上传的 SAP 收货文件...")
                    df_sap = standardize_sap_df(pd.read_csv(local_sap_file))

                st.write("正在换算箱数、核对 1 板尾数容差并生成 Excel 审计报告...")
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

if "df_campaigns" in st.session_state:
    df_campaigns = st.session_state["df_campaigns"]
    df_details = st.session_state["df_details"]
    res_date = st.session_state["check_date_label"]
    excel_path = st.session_state["excel_path"]

    df_alarms = df_campaigns[df_campaigns["IS_ALARM"]]
    df_warnings = df_campaigns[df_campaigns["IS_WARNING"]]
    total_batches = len(df_campaigns)
    alarm_batches = len(df_alarms)
    warning_batches = len(df_warnings)
    normal_batches = total_batches - alarm_batches - warning_batches

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("自动识别产品批次数", f"{total_batches} 批")
    k2.metric("🟢 正常批次 (0 ≤ 尾数 ≤ 1板)", f"{normal_batches} 批")
    k3.metric("🟡 黄灯提示 (切单/主数据)", f"{warning_batches} 批")
    k4.metric("🔴 异常预警批次", f"{alarm_batches} 批")
    k5.metric("本批自动追溯总订单数", f"{len(df_details)} 单")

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

    tab_alarm, tab_warn, tab_all, tab_orders, tab_mail = st.tabs([
        f"🔴 异常预警批次 ({alarm_batches})",
        f"🟡 黄灯切单提示 ({warning_batches})",   # <-- 新增这一项
        f"📊 全部批次汇总 ({total_batches})",
        f"🧾 逐单溯源明细 ({len(df_details)})",
        "✉️ 报警邮件预览",
    ])

    display_camp_cols = [
        "LINE", "MATERIAL_ID", "MATERIAL_DESC", "STATUS_LABEL",
        "MES_TOTAL_CASES", "SAP_TOTAL_CASES", "DELTA_CASES", "PALLET_LIMIT_CASES",
        "SAP_AFTER_CUTOFF_CASES", "SWITCH_CONTEXT", "ORDER_COUNT", "TARGET_DAY_ORDERS", "ALL_CAMPAIGN_ORDERS",
        "BATCH_MES_START", "BATCH_MES_END", "DIAGNOSIS"
    ]
    camp_col_cfg = {
        "LINE": "机台",
        "MATERIAL_ID": "物料号",
        "MATERIAL_DESC": "产品描述",
        "STATUS_LABEL": "核对结论",
        "MES_TOTAL_CASES": st.column_config.NumberColumn("MES累计(箱)", format="%.2f"),
        "SAP_TOTAL_CASES": st.column_config.NumberColumn("SAP截至24点(箱)", format="%.2f"),
        "DELTA_CASES": st.column_config.NumberColumn("24点未出仓尾数(箱)", format="%.2f"),
        "PALLET_LIMIT_CASES": st.column_config.NumberColumn("1板上限(箱)", format="%d"),
        "SAP_AFTER_CUTOFF_CASES": st.column_config.NumberColumn("今晨零点后收货(箱)", format="%.2f"),
        "SWITCH_CONTEXT": "相邻同模上下文",
        "ORDER_COUNT": "连续订单数",
        "TARGET_DAY_ORDERS": "本生产日完结单",
        "ALL_CAMPAIGN_ORDERS": "本批全部订单",
        "BATCH_MES_START": "批次起点时间",
        "BATCH_MES_END": "最新MES关单时间",
        "DIAGNOSIS": "排查诊断说明",
    }

    with tab_alarm:
        if df_alarms.empty:
            st.success("🎉 本次核对无任何 🔴 红灯重大账实异常！")
        else:
            st.dataframe(df_alarms[display_camp_cols], column_config=camp_col_cfg, use_container_width=True, hide_index=True)
            st.subheader("🔍 异常批次逐单展开核查")
            for _, a_row in df_alarms.iterrows():
                with st.expander(f"{a_row['STATUS_LABEL']} | {a_row['LINE']} - {a_row['MATERIAL_ID']} ({a_row['MATERIAL_DESC']}) — 差异: {a_row['DELTA_CASES']} 箱"):
                    st.caption(a_row["DIAGNOSIS"])
                    sub_orders = df_details[df_details["CAMPAIGN_ID"] == a_row["CAMPAIGN_ID"]]
                    st.dataframe(sub_orders, use_container_width=True, hide_index=True)

    with tab_warn:
        if df_warnings.empty:
            st.info("本次核对无 🟡 黄灯同模切单时间差或主数据缺失提示。")
        else:
            st.warning("以下批次经【相邻同模批次联立守恒校验】确认为换货号切单时间差（或主数据缺失），仅作黄灯提示，不触发红灯报警邮件：")
            st.dataframe(df_warnings[display_camp_cols], column_config=camp_col_cfg, use_container_width=True, hide_index=True)
            st.subheader("🔍 黄灯批次逐单展开查看")
            for _, w_row in df_warnings.iterrows():
                with st.expander(f"{w_row['STATUS_LABEL']} | {w_row['LINE']} - {w_row['MATERIAL_ID']} ({w_row['MATERIAL_DESC']}) — 差异: {w_row['DELTA_CASES']} 箱 | {w_row['SWITCH_CONTEXT']}"):
                    st.caption(w_row["DIAGNOSIS"])
                    sub_orders = df_details[df_details["CAMPAIGN_ID"] == w_row["CAMPAIGN_ID"]]
                    st.dataframe(sub_orders, use_container_width=True, hide_index=True)

    with tab_all:
        st.dataframe(df_campaigns[display_camp_cols], column_config=camp_col_cfg, use_container_width=True, hide_index=True)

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