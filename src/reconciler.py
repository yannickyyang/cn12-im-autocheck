from datetime import datetime
import pandas as pd


def identify_active_campaigns(
    df_opera_history: pd.DataFrame,
    target_start_dt: datetime,
    target_end_dt: datetime,
    max_gap_hours: float = 72.0,
) -> pd.DataFrame:
    """
    Trace backwards along chronological order history per machine (OPERA_LINE) to group
    contiguous runs of the same product (OPERA_MATERIAL) into Production Campaigns.
    Keep only campaigns that had at least one order active/completed in [target_start_dt, target_end_dt].
    """
    if df_opera_history is None or df_opera_history.empty:
        return pd.DataFrame()

    df = df_opera_history.copy()
    # Sort chronologically within each line
    df["_SORT_START"] = df["MES_START_DT"].fillna(df["MES_END_DT"]).fillna(pd.Timestamp("1970-01-01"))
    df["_SORT_END"] = df["MES_END_DT"].fillna(df["MES_START_DT"]).fillna(pd.Timestamp("1970-01-01"))
    df = df.sort_values(["OPERA_LINE", "_SORT_START", "_SORT_END", "ORDER_NUMBER"]).reset_index(drop=True)

    # Detect campaign boundaries per line:
    # 1) Line changes, OR 2) Material (SKU) changes, OR 3) Idle gap > max_gap_hours
    prev_line = df["OPERA_LINE"].shift(1)
    prev_mat = df["OPERA_MATERIAL"].shift(1)
    prev_end = df.groupby("OPERA_LINE")["_SORT_END"].cummax().shift(1)

    gap_hours = (df["_SORT_START"] - prev_end).dt.total_seconds() / 3600.0
    is_new_campaign = (
        (df["OPERA_LINE"] != prev_line)
        | (df["OPERA_MATERIAL"] != prev_mat)
        | (gap_hours > max_gap_hours)
    )

    df["CAMPAIGN_SEQ"] = is_new_campaign.cumsum()

    # Determine which campaigns had an order completed (or active if timestamps missing) inside target window
    if df["MES_END_DT"].notna().any():
        in_target = (df["MES_END_DT"] >= target_start_dt) & (df["MES_END_DT"] <= target_end_dt)
    else:
        in_target = pd.Series(True, index=df.index)

    active_seqs = set(df.loc[in_target, "CAMPAIGN_SEQ"].unique())
    df_active = df[df["CAMPAIGN_SEQ"].isin(active_seqs)].copy()
    if df_active.empty:
        return pd.DataFrame()

    # Build readable CAMPAIGN_ID per contiguous batch
    camp_start_map = (
        df_active.groupby("CAMPAIGN_SEQ")["_SORT_START"]
        .min()
        .dt.strftime("%m%d")
        .to_dict()
    )
    df_active["CAMPAIGN_ID"] = df_active.apply(
        lambda r: f"{r['OPERA_LINE']}_{r['OPERA_MATERIAL']}_{camp_start_map[r['CAMPAIGN_SEQ']]}_{r['CAMPAIGN_SEQ']}",
        axis=1,
    )
    df_active["IS_TARGET_DAY_ORDER"] = in_target.loc[df_active.index]
    df_active = df_active.drop(columns=["_SORT_START", "_SORT_END"])
    return df_active.reset_index(drop=True)


def reconcile_campaigns(
    df_active_orders: pd.DataFrame,
    df_sap: pd.DataFrame,
    df_specs: pd.DataFrame,
    check_date_label: str,
    float_tol: float = 0.01,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Perform two-tier reconciliation:
      1) Campaign_Summary: Total MES Cases vs Total SAP Cases across all orders in the continuous batch.
         Normal Rule: 0 <= (MES_CASES - SAP_CASES) <= Primary Packaging (1 Pallet).
      2) Order_Details: Order-by-order breakdown linked via CAMPAIGN_ID for root-cause drill-down.
    """
    if df_active_orders is None or df_active_orders.empty:
        return pd.DataFrame(), pd.DataFrame()

    # Merge order-level OPERA with SAP and Master Data
    merged = pd.merge(df_active_orders, df_sap, on="ORDER_NUMBER", how="left", indicator=True)
    merged["MISSING_IN_SAP"] = merged["_merge"] == "left_only"
    merged["SAP_QTY"] = pd.to_numeric(merged["SAP_QTY"], errors="coerce").fillna(0.0)
    merged["GR_DOC_COUNT"] = pd.to_numeric(merged["GR_DOC_COUNT"], errors="coerce").fillna(0).astype(int)

    merged = pd.merge(
        merged,
        df_specs[["MATERIAL_ID", "MATERIAL_DESC", "PCS_PER_CASE", "CASES_PER_PALLET", "SPEC_VALID"]],
        left_on="OPERA_MATERIAL",
        right_on="MATERIAL_ID",
        how="left",
    )
    merged["SPEC_VALID"] = merged["SPEC_VALID"].fillna(False)

    # Compute order-level case quantities where spec is valid
    valid_pcs = merged["PCS_PER_CASE"].where(merged["SPEC_VALID"], pd.NA)
    merged["OPERA_CASES"] = (merged["OPERA_QTY"] / valid_pcs).astype("Float64").round(2)
    merged["SAP_CASES"] = (merged["SAP_QTY"] / valid_pcs).astype("Float64").round(2)
    merged["ORDER_DELTA_EA"] = (merged["OPERA_QTY"] - merged["SAP_QTY"]).round(0)
    merged["ORDER_DELTA_CASES"] = (merged["OPERA_CASES"] - merged["SAP_CASES"]).round(2)

    # Aggregate to Campaign (Product Batch) grain
    camp_rows = []
    for camp_id, grp in merged.groupby("CAMPAIGN_ID", sort=False):
        line = grp["OPERA_LINE"].iloc[0]
        mat = grp["OPERA_MATERIAL"].iloc[0]
        mat_desc = grp["MATERIAL_DESC"].dropna().iloc[0] if grp["MATERIAL_DESC"].notna().any() else ""
        spec_valid = bool(grp["SPEC_VALID"].iloc[0])
        pcs_per_case = float(grp["PCS_PER_CASE"].iloc[0]) if spec_valid else None
        pallet_cases = float(grp["CASES_PER_PALLET"].iloc[0]) if spec_valid else None

        order_list = grp["ORDER_NUMBER"].tolist()
        target_orders = grp.loc[grp["IS_TARGET_DAY_ORDER"], "ORDER_NUMBER"].tolist()

        mes_total_ea = float(grp["OPERA_QTY"].sum())
        sap_total_ea = float(grp["SAP_QTY"].sum())
        delta_ea = round(mes_total_ea - sap_total_ea, 0)

        missing_sap_orders = grp.loc[grp["MISSING_IN_SAP"], "ORDER_NUMBER"].tolist()
        mat_mismatch_orders = grp.loc[
            (~grp["MISSING_IN_SAP"])
            & (grp["SAP_MATERIAL"].astype(str) != "")
            & (grp["OPERA_MATERIAL"].astype(str) != grp["SAP_MATERIAL"].astype(str)),
            "ORDER_NUMBER",
        ].tolist()

        mes_start = grp["MES_START_TIME"].replace("", pd.NA).dropna().min() or ""
        mes_end = grp["MES_END_TIME"].replace("", pd.NA).dropna().max() or ""
        sap_first_post = grp["SAP_FIRST_POSTING_DATE"].replace("", pd.NA).dropna().astype(str).min() or ""
        sap_last_post = grp["SAP_LAST_POSTING_DATE"].replace("", pd.NA).dropna().astype(str).max() or ""
        sap_last_sync = grp["SAP_LAST_SYNC_TIME_CN"].replace("", pd.NA).dropna().astype(str).max() or ""
        total_gr_docs = int(grp["GR_DOC_COUNT"].sum())

        if not spec_valid:
            mes_cases = None
            sap_cases = None
            delta_cases = None
            is_alarm = True
            status_code = "ALARM_MASTER_DATA"
            status_label = "🟡 主数据缺失"
            reason = f"物料 {mat} 未在 Product List 中维护有效包装规格（需补充每箱件数与每板箱数）"
        else:
            mes_cases = round(mes_total_ea / pcs_per_case, 2)
            sap_cases = round(sap_total_ea / pcs_per_case, 2)
            delta_cases = round((mes_total_ea - sap_total_ea) / pcs_per_case, 2)

            if missing_sap_orders:
                is_alarm = True
                status_code = "ALARM_MISSING_IN_SAP"
                status_label = "🔴 订单未同步SAP"
                reason = f"存在 MES 已完工但 SAP 无记录的订单: {', '.join(missing_sap_orders)}"
            elif mat_mismatch_orders:
                is_alarm = True
                status_code = "ALARM_MATERIAL_MISMATCH"
                status_label = "🔴 物料号不一致"
                reason = f"MES 与 SAP 物料号不匹配，涉及订单: {', '.join(mat_mismatch_orders)}"
            elif delta_cases < -float_tol:
                is_alarm = True
                status_code = "ALARM_SAP_GT_MES"
                status_label = "🔴 异常: SAP收货 > MES产出"
                reason = (
                    f"SAP 累计多收 {abs(delta_cases):.2f} 箱（{abs(int(delta_ea)):,} 件），"
                    f"请排查贴错标签、串单收货或 MES 断线漏计数"
                )
            elif delta_cases > pallet_cases + float_tol:
                is_alarm = True
                status_code = "ALARM_OVER_1_PALLET"
                status_label = "🔴 异常: 未收货超1板"
                reason = (
                    f"MES 累计比 SAP 多 {delta_cases:.2f} 箱（{int(delta_ea):,} 件），"
                    f"超出 1 板上限（{int(pallet_cases)} 箱），请排查漏扫码收货、质量扣留或报废"
                )
            else:
                is_alarm = False
                status_code = "NORMAL"
                status_label = "🟢 正常 (1板容差内)"
                reason = f"累计尾数 {delta_cases:.2f} 箱（在 0 ~ {int(pallet_cases)} 箱的 1 板正常交接范围内）"

        camp_rows.append({
            "CHECK_DATE": check_date_label,
            "CAMPAIGN_ID": camp_id,
            "LINE": line,
            "MATERIAL_ID": mat,
            "MATERIAL_DESC": mat_desc,
            "ORDER_COUNT": len(order_list),
            "TARGET_DAY_ORDERS": ", ".join(target_orders),
            "ALL_CAMPAIGN_ORDERS": ", ".join(order_list),
            "PCS_PER_CASE": int(pcs_per_case) if pcs_per_case else None,
            "PALLET_LIMIT_CASES": int(pallet_cases) if pallet_cases else None,
            "MES_TOTAL_CASES": mes_cases,
            "SAP_TOTAL_CASES": sap_cases,
            "DELTA_CASES": delta_cases,
            "MES_TOTAL_EA": int(mes_total_ea),
            "SAP_TOTAL_EA": int(sap_total_ea),
            "DELTA_EA": int(delta_ea),
            "GR_DOC_COUNT": total_gr_docs,
            "BATCH_MES_START": mes_start,
            "BATCH_MES_END": mes_end,
            "SAP_FIRST_POSTING_DATE": sap_first_post,
            "SAP_LAST_POSTING_DATE": sap_last_post,
            "SAP_LAST_SYNC_TIME_CN": sap_last_sync,
            "IS_ALARM": is_alarm,
            "STATUS_CODE": status_code,
            "STATUS_LABEL": status_label,
            "DIAGNOSIS": reason,
        })

    df_campaigns = pd.DataFrame(camp_rows).sort_values(
        ["IS_ALARM", "LINE", "BATCH_MES_END"], ascending=[False, True, False]
    ).reset_index(drop=True)

    # Attach campaign status back to order details for easy filtering
    status_map = df_campaigns.set_index("CAMPAIGN_ID")["STATUS_LABEL"].to_dict()
    merged["CAMPAIGN_STATUS"] = merged["CAMPAIGN_ID"].map(status_map)

    detail_cols = [
        "CAMPAIGN_ID", "CAMPAIGN_STATUS", "OPERA_LINE", "ORDER_NUMBER", "IS_TARGET_DAY_ORDER",
        "OPERA_MATERIAL", "MATERIAL_DESC", "PCS_PER_CASE", "CASES_PER_PALLET",
        "OPERA_CASES", "SAP_CASES", "ORDER_DELTA_CASES",
        "OPERA_QTY", "SAP_QTY", "ORDER_DELTA_EA",
        "GR_DOC_COUNT", "MES_START_TIME", "MES_END_TIME",
        "SAP_FIRST_POSTING_DATE", "SAP_LAST_POSTING_DATE", "SAP_LAST_SYNC_TIME_CN",
        "SAP_WORK_CENTER", "SAP_MATERIAL"
    ]
    df_details = merged[detail_cols].sort_values(
        ["OPERA_LINE", "CAMPAIGN_ID", "MES_START_TIME", "ORDER_NUMBER"]
    ).reset_index(drop=True)

    return df_campaigns, df_details
