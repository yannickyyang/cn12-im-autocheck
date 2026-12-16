from pathlib import Path
import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation


CAMPAIGN_HEADERS_CN = {
    "CHECK_DATE": "核对日期",
    "LINE": "机台/产线",
    "MATERIAL_ID": "物料编码",
    "MATERIAL_DESC": "产品描述",
    "STATUS_LABEL": "核对状态",
    "DELTA_CASES": "累计差异(箱)",
    "PALLET_LIMIT_CASES": "1板容差上限(箱)",
    "MES_TOTAL_CASES": "MES累计产量(箱)",
    "SAP_TOTAL_CASES": "SAP截至24点收货(箱)",
    "SAP_AFTER_CUTOFF_CASES": "今晨零点后交班罐收货(箱)",
    "PCS_PER_CASE": "每箱件数(EA/箱)",
    "MES_TOTAL_EA": "MES累计产量(件)",
    "SAP_TOTAL_EA": "SAP累计收货(件)",
    "DELTA_EA": "累计差异(件)",
    "ORDER_COUNT": "本批订单数",
    "TARGET_DAY_ORDERS": "当日完结订单号",
    "ALL_CAMPAIGN_ORDERS": "本批包含全部订单号",
    "GR_DOC_COUNT": "SAP收货凭证数",
    "BATCH_MES_START": "本批MES开始时间",
    "BATCH_MES_END": "本批MES结束时间",
    "SAP_FIRST_POSTING_DATE": "SAP首次过账日",
    "SAP_LAST_POSTING_DATE": "SAP末次过账日",
    "SAP_LAST_SYNC_TIME_CN": "Snowflake最新同步(北京)",
    "DIAGNOSIS": "系统诊断说明",
}

DETAIL_HEADERS_CN = {
    "CAMPAIGN_ID": "批次ID",
    "CAMPAIGN_STATUS": "所属批次状态",
    "OPERA_LINE": "机台/产线",
    "ORDER_NUMBER": "生产订单号",
    "IS_TARGET_DAY_ORDER": "是否核对日完结单",
    "OPERA_MATERIAL": "物料编码",
    "MATERIAL_DESC": "产品描述",
    "PCS_PER_CASE": "每箱件数",
    "CASES_PER_PALLET": "每板箱数",
    "OPERA_CASES": "单笔MES(箱)",
    "SAP_CASES": "单笔SAP_截至24点(箱)",
    "SAP_AFTER_CUTOFF_CASES": "单笔SAP_零点后收货(箱)",
    "ORDER_DELTA_CASES": "单笔差异(箱)",
    "OPERA_QTY": "单笔MES(件)",
    "SAP_QTY": "单笔SAP(件)",
    "ORDER_DELTA_EA": "单笔差异(件)",
    "GR_DOC_COUNT": "SAP收货次数",
    "MES_START_TIME": "MES订单开始时间",
    "MES_END_TIME": "MES订单结束时间",
    "SAP_FIRST_POSTING_DATE": "SAP首次过账日",
    "SAP_LAST_POSTING_DATE": "SAP末次过账日",
    "SAP_LAST_SYNC_TIME_CN": "Snowflake同步时间",
}


def export_reconciliation_excel(
    df_campaigns: pd.DataFrame,
    df_details: pd.DataFrame,
    output_path: str | Path,
) -> Path:
    """Export a styled, multi-tab Excel workbook with Dashboard KPIs & embedded chart."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()

    # Palette (Muted Slate & Desaturated Status Fills)
    header_fill = PatternFill("solid", fgColor="1E3A5F")
    subhdr_fill = PatternFill("solid", fgColor="334155")
    card_fill = PatternFill("solid", fgColor="F1F5F9")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    title_font = Font(name="Microsoft YaHei", size=14, bold=True, color="1E3A5F")
    kpi_num_font = Font(name="Microsoft YaHei", size=16, bold=True, color="0F172A")
    kpi_lbl_font = Font(name="Microsoft YaHei", size=9, bold=True, color="475569")
    body_font = Font(name="Microsoft YaHei", size=10, color="1E293B")
    bold_font = Font(name="Microsoft YaHei", size=10, bold=True, color="1E293B")

    red_fill = PatternFill("solid", fgColor="FEE2E2")
    yellow_fill = PatternFill("solid", fgColor="FEF3C7")
    green_fill = PatternFill("solid", fgColor="DCFCE7")
    zebra_fill = PatternFill("solid", fgColor="F8FAFC")
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    # ------------------------------------------------------------------
    # Sheet 0: Executive Dashboard & Bar Chart
    # ------------------------------------------------------------------
    ws_dash = wb.active
    ws_dash.title = "0_核对总览看板"
    ws_dash.views.sheetView[0].showGridLines = False

    check_date_str = str(df_campaigns["CHECK_DATE"].iloc[0]) if not df_campaigns.empty else ""
    ws_dash["B2"] = f"CN12 注塑车间 OPERA vs SAP 连续批次产量核对看板 ({check_date_str})"
    ws_dash["B2"].font = title_font
    ws_dash["B3"] = "判定规则：按同机台同产品连续生产订单汇总箱数；每箱件数 = Third × Secondary Packaging，正常交接尾数范围：0 ≤ (MES累计箱数 - SAP累计箱数) ≤ Primary Packaging (1板箱数)"
    ws_dash["B3"].font = Font(name="Microsoft YaHei", size=9, italic=True, color="64748B")

    total_batches = len(df_campaigns)
    alarm_batches = int(df_campaigns["IS_ALARM"].sum()) if not df_campaigns.empty else 0
    normal_batches = total_batches - alarm_batches
    total_orders = len(df_details)

    kpis = [
        ("B", "核对连续批次数", total_batches, card_fill),
        ("D", "正常批次 (≤1板容差)", normal_batches, green_fill),
        ("F", "异常预警批次", alarm_batches, red_fill if alarm_batches > 0 else card_fill),
        ("H", "追溯关联总订单数", total_orders, card_fill),
    ]
    for col_let, lbl, val, fl in kpis:
        c_lbl = ws_dash[f"{col_let}5"]
        c_val = ws_dash[f"{col_let}6"]
        c_lbl.value = lbl
        c_lbl.font = kpi_lbl_font
        c_lbl.fill = fl
        c_lbl.alignment = Alignment(horizontal="center", vertical="center")
        c_lbl.border = thin_border

        c_val.value = val
        c_val.font = kpi_num_font
        c_val.fill = fl
        c_val.alignment = Alignment(horizontal="center", vertical="center")
        c_val.border = thin_border
        ws_dash.column_dimensions[col_let].width = 22

    ws_dash.row_dimensions[5].height = 20
    ws_dash.row_dimensions[6].height = 30

    # Mini chart data table starting at row 24 on Dashboard
    chart_df = df_campaigns.dropna(subset=["DELTA_CASES", "PALLET_LIMIT_CASES"]).head(20).copy()
    if not chart_df.empty:
        start_r = 24
        ws_dash.cell(row=start_r, column=2, value="机台_物料").font = header_font
        ws_dash.cell(row=start_r, column=2).fill = subhdr_fill
        ws_dash.cell(row=start_r, column=3, value="累计差异(箱)").font = header_font
        ws_dash.cell(row=start_r, column=3).fill = subhdr_fill
        ws_dash.cell(row=start_r, column=4, value="1板容差上限(箱)").font = header_font
        ws_dash.cell(row=start_r, column=4).fill = subhdr_fill

        for idx, (_, r) in enumerate(chart_df.iterrows(), start=start_r + 1):
            ws_dash.cell(row=idx, column=2, value=f"{r['LINE']}-{r['MATERIAL_ID']}").font = body_font
            ws_dash.cell(row=idx, column=3, value=float(r["DELTA_CASES"])).number_format = "0.00"
            ws_dash.cell(row=idx, column=4, value=float(r["PALLET_LIMIT_CASES"])).number_format = "0"

        end_r = start_r + len(chart_df)
        chart = BarChart()
        chart.type = "col"
        chart.style = 10
        chart.grouping = "clustered"
        chart.title = "各机台连续批次：累计差异(箱) vs 1板容差上限(箱)"
        chart.y_axis.title = "箱数 (Cases)"
        chart.x_axis.title = "机台 - 物料"
        data_ref = Reference(ws_dash, min_col=3, min_row=start_r, max_col=4, max_row=end_r)
        cats_ref = Reference(ws_dash, min_col=2, min_row=start_r + 1, max_row=end_r)
        chart.add_data(data_ref, titles_from_data=True)
        chart.set_categories(cats_ref)
        chart.width = 24
        chart.height = 10.5
        ws_dash.add_chart(chart, "B8")

    # ------------------------------------------------------------------
    # Helper to write data sheets with formulas, filters & formatting
    # ------------------------------------------------------------------
    def _write_sheet(ws, df_src: pd.DataFrame, col_map: dict, add_followup_cols: bool = False):
        cols = [c for c in col_map.keys() if c in df_src.columns]
        headers = [col_map[c] for c in cols]
        if add_followup_cols:
            headers += ["跟进状态", "现场核查原因及处理结论"]

        ws.append(headers)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = thin_border
        ws.row_dimensions[1].height = 28

        for r_idx, (_, row) in enumerate(df_src.iterrows(), start=2):
            vals = [row[c] if pd.notna(row[c]) else "" for c in cols]
            if add_followup_cols:
                vals += ["待核查" if row.get("IS_ALARM", False) else "无需跟进", ""]
            ws.append(vals)

            status_txt = str(row.get("STATUS_LABEL", row.get("CAMPAIGN_STATUS", "")))
            row_fill = zebra_fill if r_idx % 2 == 0 else None
            status_fill = None
            if "🔴" in status_txt:
                status_fill = red_fill
            elif "🟡" in status_txt:
                status_fill = yellow_fill
            elif "🟢" in status_txt:
                status_fill = green_fill

            for c_idx in range(1, len(vals) + 1):
                cell = ws.cell(row=r_idx, column=c_idx)
                cell.font = bold_font if headers[c_idx - 1] in ("核对状态", "累计差异(箱)") else body_font
                cell.border = thin_border
                if headers[c_idx - 1] in ("核对状态", "所属批次状态") and status_fill:
                    cell.fill = status_fill
                elif row_fill:
                    cell.fill = row_fill

                if isinstance(cell.value, float):
                    cell.number_format = "#,##0.00"
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                elif isinstance(cell.value, int):
                    cell.number_format = "#,##0"
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                else:
                    cell.alignment = Alignment(vertical="center", wrap_text=(headers[c_idx - 1] == "系统诊断说明"))

        # Add Summary Totals row using Excel SUM formulas when rows exist
        if len(df_src) > 0:
            tot_row = len(df_src) + 2
            ws.cell(row=tot_row, column=1, value="合计 (Total)").font = bold_font
            for c_idx, h_name in enumerate(headers, start=1):
                c_cell = ws.cell(row=tot_row, column=c_idx)
                c_cell.border = thin_border
                c_cell.fill = card_fill
                if any(k in h_name for k in ["产量(", "收货(", "差异(", "订单数", "凭证数", "次数"]):
                    col_let = get_column_letter(c_idx)
                    c_cell.value = f"=SUM({col_let}2:{col_let}{tot_row - 1})"
                    c_cell.font = bold_font
                    c_cell.number_format = "#,##0.00" if "(箱)" in h_name else "#,##0"
                    c_cell.alignment = Alignment(horizontal="right", vertical="center")

        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(len(df_src) + 1, 2)}"

        if add_followup_cols and len(df_src) > 0:
            status_col_letter = get_column_letter(len(headers) - 1)
            dv = DataValidation(type="list", formula1='"待核查,已核查闭环,无需跟进"', allow_blank=True)
            ws.add_data_validation(dv)
            dv.add(f"{status_col_letter}2:{status_col_letter}{len(df_src) + 1}")

        for c_idx, h_text in enumerate(headers, start=1):
            col_letter = get_column_letter(c_idx)
            sample_vals = [str(ws.cell(row=r, column=c_idx).value or "") for r in range(2, min(len(df_src) + 2, 40))]
            max_len = max([len(h_text) * 2] + [min(len(v) + 4, 48) for v in sample_vals])
            ws.column_dimensions[col_letter].width = max(max_len, 13)

    # Sheet 1: Alarms Only
    ws_alarms = wb.create_sheet(title="1_异常预警批次")
    df_alarms = df_campaigns[df_campaigns["IS_ALARM"]].copy() if not df_campaigns.empty else pd.DataFrame(columns=CAMPAIGN_HEADERS_CN.keys())
    _write_sheet(ws_alarms, df_alarms, CAMPAIGN_HEADERS_CN, add_followup_cols=True)

    # Sheet 2: All Campaigns Summary
    ws_all = wb.create_sheet(title="2_全部批次汇总")
    _write_sheet(ws_all, df_campaigns, CAMPAIGN_HEADERS_CN, add_followup_cols=True)

    # Sheet 3: Order-by-Order Details
    ws_det = wb.create_sheet(title="3_逐单溯源明细")
    _write_sheet(ws_det, df_details, DETAIL_HEADERS_CN, add_followup_cols=False)

    wb.save(output_path)
    return output_path
