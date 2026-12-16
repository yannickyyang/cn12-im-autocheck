import math
from functools import reduce
from datetime import datetime
import pandas as pd


def _to_naive_datetime(series: pd.Series) -> pd.Series:
    """Force any object/string/tz-aware series into clean datetime64[ns] for cummax."""
    s = pd.to_datetime(series, errors="coerce")
    if getattr(s.dt, "tz", None) is not None:
        s = s.dt.tz_localize(None)
    return s


def _assign_campaigns(df_opera_history: pd.DataFrame, df_specs: pd.DataFrame = None) -> pd.DataFrame:
    """
    Sort orders chronologically per machine by actual completion timestamp (_SORT_END),
    preventing pre-created orders (whose MES_START_DT is 00:00:00) from inverting sequence order.
    """
    df = df_opera_history.copy()
    start_dt = _to_naive_datetime(df["MES_START_DT"])
    end_dt = _to_naive_datetime(df["MES_END_DT"])

    df["_SORT_START"] = start_dt.fillna(end_dt).fillna(pd.Timestamp("1970-01-01"))
    df["_SORT_END"] = end_dt.fillna(start_dt).fillna(pd.Timestamp("1970-01-01"))
    # 以精确到秒的真实关单时间 _SORT_END 作为第一排序键
    df = df.sort_values(["OPERA_LINE", "_SORT_END", "_SORT_START", "ORDER_NUMBER"]).reset_index(drop=True)

    df["_START_DAY"] = df["_SORT_START"].dt.floor("D")
    df["_EFF_END_DAY"] = (df["_SORT_END"] - pd.Timedelta(hours=4)).dt.floor("D")

    if df_specs is not None and not df_specs.empty and "MOLD_FAMILY" in df_specs.columns:
        mold_map = df_specs.set_index("MATERIAL_ID")["MOLD_FAMILY"].to_dict()
        df["_MOLD_FAMILY"] = df["OPERA_MATERIAL"].astype(str).map(mold_map).fillna(df["OPERA_MATERIAL"].astype(str))
    else:
        df["_MOLD_FAMILY"] = df["OPERA_MATERIAL"].astype(str)

    prev_line = df["OPERA_LINE"].shift(1)
    prev_mat = df["OPERA_MATERIAL"].shift(1)
    prev_mold = df["_MOLD_FAMILY"].shift(1)
    prev_eff_end_day = df.groupby("OPERA_LINE")["_EFF_END_DAY"].shift(1)

    # 相邻完结单的生产归属日相差 > 1 天（且当前单开始日也与前单归属日相差 > 1 天），判定中间存在无订单停机日
    end_day_gap = (df["_EFF_END_DAY"] - prev_eff_end_day).dt.days.fillna(999)
    start_day_gap = (df["_START_DAY"] - prev_eff_end_day).dt.days.fillna(999)
    has_empty_prod_day = (end_day_gap > 1) & (start_day_gap > 1)

    time_break = (df["OPERA_LINE"] != prev_line) | has_empty_prod_day

    df["CAMPAIGN_SEQ"] = (time_break | (df["OPERA_MATERIAL"] != prev_mat)).cumsum()
    df["MOLD_RUN_SEQ"] = (time_break | (df["_MOLD_FAMILY"] != prev_mold)).cumsum()
    return df


def _resolve_immediate_same_mold_neighbors(df: pd.DataFrame, active_seqs: set[int]) -> tuple[dict, dict, set]:
    """Locate immediate preceding and following single-SKU campaigns within the same continuous MOLD_RUN_SEQ."""
    camp_meta = (
        df.groupby("CAMPAIGN_SEQ", as_index=False)
        .agg(
            OPERA_LINE=("OPERA_LINE", "first"),
            MOLD_RUN_SEQ=("MOLD_RUN_SEQ", "first"),
            FIRST_IDX=("CAMPAIGN_SEQ", lambda s: s.index.min()),
        )
        .sort_values(["OPERA_LINE", "FIRST_IDX"])
        .reset_index(drop=True)
    )

    prev_neighbor_map = {}
    next_neighbor_map = {}
    context_seqs = set()

    for _, grp in camp_meta.groupby("MOLD_RUN_SEQ", sort=False):
        seq_list = grp["CAMPAIGN_SEQ"].tolist()
        for i, seq in enumerate(seq_list):
            if seq not in active_seqs:
                continue
            p_seq = seq_list[i - 1] if i > 0 else None
            n_seq = seq_list[i + 1] if i + 1 < len(seq_list) else None
            prev_neighbor_map[seq] = p_seq
            next_neighbor_map[seq] = n_seq
            if p_seq is not None and p_seq not in active_seqs:
                context_seqs.add(p_seq)
            if n_seq is not None and n_seq not in active_seqs:
                context_seqs.add(n_seq)

    return prev_neighbor_map, next_neighbor_map, context_seqs


def find_unterminated_campaigns(
    df_opera_history: pd.DataFrame,
    target_start_dt: datetime,
    target_end_dt: datetime,
    window_start_dt: datetime,
    df_specs: pd.DataFrame = None,
) -> list[str]:
    """Ensure both active campaigns AND their preceding same-mold context campaigns are untruncated."""
    if df_opera_history is None or df_opera_history.empty:
        return []

    df = _assign_campaigns(df_opera_history, df_specs=df_specs)
    end_dt = _to_naive_datetime(df["MES_END_DT"])
    if end_dt.notna().any():
        in_target = (end_dt > target_start_dt) & (end_dt <= target_end_dt)
    else:
        in_target = pd.Series(True, index=df.index)

    active_seqs = set(df.loc[in_target, "CAMPAIGN_SEQ"].unique())
    if not active_seqs:
        return []

    _, _, context_seqs = _resolve_immediate_same_mold_neighbors(df, active_seqs)
    must_complete_seqs = active_seqs | context_seqs

    unterminated_lines = []
    win_start_day = pd.Timestamp(window_start_dt).floor("D")

    for seq in must_complete_seqs:
        camp_grp = df[df["CAMPAIGN_SEQ"] == seq]
        line = camp_grp["OPERA_LINE"].iloc[0]
        first_idx = camp_grp.index.min()

        earlier_on_line = df[(df["OPERA_LINE"] == line) & (df.index < first_idx)]
        if not earlier_on_line.empty:
            continue

        earliest_order_day = camp_grp["_START_DAY"].min()
        if (earliest_order_day - win_start_day).days <= 1:
            unterminated_lines.append(line)

    return sorted(set(unterminated_lines))


def identify_active_campaigns(
    df_opera_history: pd.DataFrame,
    target_start_dt: datetime,
    target_end_dt: datetime,
    df_specs: pd.DataFrame = None,
) -> pd.DataFrame:
    """
    Return Primary Active orders (IS_CONTEXT_ORDER = False) plus immediately adjacent same-mold
    Context orders (IS_CONTEXT_ORDER = True) so SAP receipts are fetched together for cross-validation.
    """
    if df_opera_history is None or df_opera_history.empty:
        return pd.DataFrame()

    df = _assign_campaigns(df_opera_history, df_specs=df_specs)
    end_dt = _to_naive_datetime(df["MES_END_DT"])

    if end_dt.notna().any():
        in_target = (end_dt > target_start_dt) & (end_dt <= target_end_dt)
    else:
        in_target = pd.Series(True, index=df.index)

    active_seqs = set(df.loc[in_target, "CAMPAIGN_SEQ"].unique())
    if not active_seqs:
        return pd.DataFrame()

    prev_neighbor_map, next_neighbor_map, context_seqs = _resolve_immediate_same_mold_neighbors(df, active_seqs)
    all_needed_seqs = active_seqs | context_seqs
    df_selected = df[df["CAMPAIGN_SEQ"].isin(all_needed_seqs)].copy()

    camp_start_map = (
        df_selected.groupby("CAMPAIGN_SEQ")["_SORT_START"]
        .min()
        .dt.strftime("%m%d")
        .to_dict()
    )
    camp_id_map = {
        seq: f"{grp.iloc[0]['OPERA_LINE']}_{grp.iloc[0]['OPERA_MATERIAL']}_{camp_start_map[seq]}_{seq}"
        for seq, grp in df_selected.groupby("CAMPAIGN_SEQ")
    }

    midshift_open_tail_map = {}
    for seq in active_seqs:
        camp_grp = df[df["CAMPAIGN_SEQ"] == seq]
        line = camp_grp["OPERA_LINE"].iloc[0]
        last_idx = camp_grp.index.max()
        has_any_later_completed = not df[(df["OPERA_LINE"] == line) & (df.index > last_idx)].empty
        last_end_ts = _to_naive_datetime(pd.Series([camp_grp.loc[last_idx, "MES_END_DT"]])).iloc[0]
        is_midshift = False
        if pd.notna(last_end_ts):
            hm = last_end_ts.hour * 60 + last_end_ts.minute
            is_midshift = 240 <= hm < (23 * 60 + 30)
        midshift_open_tail_map[seq] = is_midshift and (not has_any_later_completed)

    df_selected["CAMPAIGN_ID"] = df_selected["CAMPAIGN_SEQ"].map(camp_id_map)
    df_selected["IS_CONTEXT_ORDER"] = ~df_selected["CAMPAIGN_SEQ"].isin(active_seqs)
    df_selected["IS_TARGET_DAY_ORDER"] = in_target.loc[df_selected.index]
    df_selected["PREV_SAME_MOLD_CAMP_ID"] = df_selected["CAMPAIGN_SEQ"].map(
        lambda s: camp_id_map.get(prev_neighbor_map.get(s)) or ""
    )
    df_selected["NEXT_SAME_MOLD_CAMP_ID"] = df_selected["CAMPAIGN_SEQ"].map(
        lambda s: camp_id_map.get(next_neighbor_map.get(s)) or ""
    )
    df_selected["IS_MIDSHIFT_OPEN_TAIL"] = df_selected["CAMPAIGN_SEQ"].map(
        lambda s: bool(midshift_open_tail_map.get(s, False))
    )

    df_selected = df_selected.drop(
        columns=["_SORT_START", "_SORT_END", "_START_DAY", "_EFF_END_DAY", "_MOLD_FAMILY"]
    )
    return df_selected.reset_index(drop=True)


def _verify_order_switch_by_conservation(
    curr_metric: dict,
    prev_metric: dict | None,
    next_metric: dict | None,
    float_tol_cases: float = 0.01,
) -> tuple[bool, str]:
    """
    Zero-magic-number physical conservation cross-check across adjacent same-mold campaigns.
    """
    pcs_per_case = curr_metric["pcs_per_case"]
    pallet_ea = curr_metric["pallet_ea"]
    delta_ea = curr_metric["delta_ea"]
    tol_ea = max(1.0, float_tol_cases * pcs_per_case)

    valid_prev = prev_metric if (prev_metric and prev_metric["spec_valid"]) else None
    valid_next = next_metric if (next_metric and next_metric["spec_valid"]) else None

    # Case 1: Current single-SKU batch has MES < SAP (-1 Pallet < delta < 0)
    if delta_ea < -tol_ea:
        if delta_ea <= -(pallet_ea - tol_ea):
            return False, ""

        pos_neighbors = []
        if valid_prev and valid_prev["delta_ea"] > tol_ea:
            pos_neighbors.append(("前序同模批次", valid_prev))
        if valid_next and valid_next["delta_ea"] > tol_ea:
            pos_neighbors.append(("后序同模批次", valid_next))

        for label, nb in pos_neighbors:
            comb_ea = delta_ea + nb["delta_ea"]
            if comb_ea >= -tol_ea:
                comb_cases = comb_ea / pcs_per_case
                return True, (
                    f"经与{label} {nb['mat']}(单号 {nb['orders_short']}) 联立守恒校验："
                    f"相邻批次 MES 多计 +{nb['delta_cases']:.2f} 箱（+{int(nb['delta_ea']):,} 件），"
                    f"两批合并净尾数 +{max(0.0, comb_cases):.2f} 箱 ≥ 0（总脱模量 ≥ 总收货量），"
                    f"确认为同模换货号时电脑切单与现场换 HU 标签不同步所致"
                )

        if len(pos_neighbors) == 2:
            nb1, nb2 = pos_neighbors[0][1], pos_neighbors[1][1]
            comb_ea = delta_ea + nb1["delta_ea"] + nb2["delta_ea"]
            if comb_ea >= -tol_ea:
                comb_cases = comb_ea / pcs_per_case
                return True, (
                    f"经与前后同模批次 {nb1['mat']} 及 {nb2['mat']} 联立守恒校验："
                    f"相邻两批合计多计 +{(nb1['delta_ea'] + nb2['delta_ea']) / pcs_per_case:.2f} 箱，"
                    f"三批合并净尾数 +{max(0.0, comb_cases):.2f} 箱 ≥ 0，确认为首尾同模切单时间差所致"
                )

        if valid_next is None and curr_metric.get("is_midshift_open_tail", False):
            return True, (
                f"本批末单于班中（{curr_metric['mes_end'][-8:]}）提前关单且接产新单尚在运行未完结，"
                f"负偏差（{curr_metric['delta_cases']:.2f} 箱）小于 1 整板，疑似结批提前切单所致（待后序订单关单后可联立复核）"
            )

        return False, ""

    # Case 2: Current single-SKU batch absorbed neighbor's shots (1 Pallet < delta < 2 Pallets)
    if delta_ea > pallet_ea + tol_ea:
        if delta_ea >= (2.0 * pallet_ea - tol_ea):
            return False, ""

        neg_neighbors = []
        if valid_prev and valid_prev["delta_ea"] < -tol_ea:
            neg_neighbors.append(("前序同模批次", valid_prev))
        if valid_next and valid_next["delta_ea"] < -tol_ea:
            neg_neighbors.append(("后序同模批次", valid_next))

        for label, nb in neg_neighbors:
            comb_ea = delta_ea + nb["delta_ea"]
            tail_pallet_ea = pallet_ea if label == "前序同模批次" else nb["pallet_ea"]
            if -tol_ea <= comb_ea <= (tail_pallet_ea + tol_ea):
                comb_cases = comb_ea / pcs_per_case
                return True, (
                    f"经与{label} {nb['mat']}(单号 {nb['orders_short']}) 联立守恒校验："
                    f"相邻批次 MES 少计 {nb['delta_cases']:.2f} 箱（{int(nb['delta_ea']):,} 件），"
                    f"两批合并后机台净尾数 {max(0.0, comb_cases):.2f} 箱严格落回 0~1 板容差内，"
                    f"确认为吸收了相邻同模批次切单时间差产量"
                )

        if len(neg_neighbors) == 2:
            nb1, nb2 = neg_neighbors[0][1], neg_neighbors[1][1]
            comb_ea = delta_ea + nb1["delta_ea"] + nb2["delta_ea"]
            if -tol_ea <= comb_ea <= (nb2["pallet_ea"] + tol_ea):
                comb_cases = comb_ea / pcs_per_case
                return True, (
                    f"经与前后同模负偏差批次 {nb1['mat']} / {nb2['mat']} 联立守恒校验："
                    f"合并净尾数 {max(0.0, comb_cases):.2f} 箱落回 0~1 板容差内，确认为吸收了相邻批次切单产量"
                )

    return False, ""

def _infer_active_cavity(eas: list[int]) -> int | None:
    """Infer active mold cavity count in [12..144] from order OPERA_QTY greatest common divisors."""
    clean_eas = [int(round(q)) for q in eas if q and q > 0]
    if not clean_eas:
        return None

    overall_g = reduce(math.gcd, clean_eas)
    if 12 <= overall_g <= 144:
        return overall_g
    if overall_g > 144:
        divs = [d for d in range(12, 145) if overall_g % d == 0]
        if divs:
            return max(divs)

    # Fallback when 1 cavity was plugged mid-campaign: check consecutive pairwise GCDs
    pair_cavs = []
    for i in range(len(clean_eas) - 1):
        pg = math.gcd(clean_eas[i], clean_eas[i + 1])
        if 12 <= pg <= 144:
            pair_cavs.append(pg)
        elif pg > 144:
            divs = [d for d in range(12, 145) if pg % d == 0]
            if divs:
                pair_cavs.append(max(divs))

    if pair_cavs:
        return int(pd.Series(pair_cavs).mode().iloc[0])
    return None


def _verify_shot_rounding_underfill(
    grp: pd.DataFrame,
    mes_total_ea: float,
    sap_by_cutoff_ea: float,
    pcs_per_case: float,
    pallet_cases: float,
    float_tol_cases: float = 0.01,
) -> tuple[bool, str]:
    """
    Zero-magic-number physical check for integer-shot-per-box underfill accumulation:
      1) At least 2 uninterrupted daily orders (consecutive MES_END_TIME gap <= 28h, rejecting breakdown runs).
      2) Active cavity C in [12..144] does NOT evenly divide nominal PCS_PER_CASE (PCS_PER_CASE % C > 0).
      3) Recomputing packed boxes at integer floor shots (floor(PCS_PER_CASE / C) * C) restores
         remaining machine leftover strictly back into [0, 1 Pallet].
    """
    if len(grp) < 2 or sap_by_cutoff_ea <= 0:
        return False, ""

    pallet_ea = pcs_per_case * pallet_cases
    delta_ea = mes_total_ea - sap_by_cutoff_ea
    tol_ea = max(1.0, float_tol_cases * pcs_per_case)

    # Nominal deficit must never reach or exceed 1 full pallet
    if delta_ea <= -(pallet_ea - tol_ea):
        return False, ""

    # Enforce uninterrupted daily close cadence (rejects mid-campaign breakdown/restart gaps > 28h)
    end_dts = _to_naive_datetime(grp["MES_END_TIME"]).dropna().sort_values()
    if len(end_dts) >= 2:
        max_gap_hrs = (end_dts.diff().dropna().dt.total_seconds() / 3600.0).max()
        if max_gap_hrs > 28.0:
            return False, ""

    cav = _infer_active_cavity(grp["OPERA_QTY"].tolist())
    std_pcs = int(round(pcs_per_case))
    if cav is None or (std_pcs % cav == 0):
        return False, ""

    floor_shots = std_pcs // cav
    if floor_shots < 1:
        return False, ""

    floor_pcs_per_case = floor_shots * cav
    sap_cases = sap_by_cutoff_ea / pcs_per_case
    min_required_ea = sap_cases * floor_pcs_per_case
    restored_leftover_ea = mes_total_ea - min_required_ea
    max_pallet_floor_ea = pallet_cases * floor_pcs_per_case

    if -tol_ea <= restored_leftover_ea <= (max_pallet_floor_ea + tol_ea):
        restored_cases = max(0.0, restored_leftover_ea / floor_pcs_per_case)
        short_per_case = std_pcs - floor_pcs_per_case
        return True, (
            f"检测到当前运行腔数约 {cav} 腔，标准满箱 {std_pcs:,} 件折合 {std_pcs / cav:.3f} 模（非整数模）；"
            f"按整数计模下界 {floor_shots} 模/箱（{floor_pcs_per_case:,} 件/箱，每箱最多短装 {short_per_case} 件）还原后，"
            f"机台实际净尾数约 +{restored_cases:.2f} 箱（落在 0~{int(pallet_cases)} 箱的 1 板范围内），"
            f"提示入库产品存在轻微计模短装（不满箱）累积微差"
        )

    return False, ""


def reconcile_campaigns(
    df_active_orders: pd.DataFrame,
    df_sap: pd.DataFrame,
    df_specs: pd.DataFrame,
    check_date_label: str,
    float_tol: float = 0.01,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    if df_active_orders is None or df_active_orders.empty:
        return pd.DataFrame(), pd.DataFrame()

    df_orders = df_active_orders.copy()
    if "IS_CONTEXT_ORDER" not in df_orders.columns:
        df_orders["IS_CONTEXT_ORDER"] = False

    merged = pd.merge(df_orders, df_sap, on="ORDER_NUMBER", how="left", indicator=True)
    merged["MISSING_IN_SAP"] = merged["_merge"] == "left_only"
    merged["SAP_QTY"] = pd.to_numeric(merged["SAP_QTY"], errors="coerce").fillna(0.0)
    if "SAP_QTY_AFTER_CUTOFF" not in merged.columns:
        merged["SAP_QTY_AFTER_CUTOFF"] = 0.0
    else:
        merged["SAP_QTY_AFTER_CUTOFF"] = pd.to_numeric(merged["SAP_QTY_AFTER_CUTOFF"], errors="coerce").fillna(0.0)
    merged["GR_DOC_COUNT"] = pd.to_numeric(merged["GR_DOC_COUNT"], errors="coerce").fillna(0).astype(int)

    spec_cols = [c for c in ["MATERIAL_ID", "MATERIAL_DESC", "MOLD_FAMILY", "PCS_PER_CASE", "CASES_PER_PALLET", "SPEC_VALID"] if c in df_specs.columns]
    merged = pd.merge(
        merged,
        df_specs[spec_cols],
        left_on="OPERA_MATERIAL",
        right_on="MATERIAL_ID",
        how="left",
    )
    merged["SPEC_VALID"] = merged["SPEC_VALID"].fillna(False)

    valid_pcs = merged["PCS_PER_CASE"].where(merged["SPEC_VALID"], pd.NA)
    merged["OPERA_CASES"] = (merged["OPERA_QTY"] / valid_pcs).astype("Float64").round(2)
    merged["SAP_CASES"] = (merged["SAP_QTY"] / valid_pcs).astype("Float64").round(2)
    merged["SAP_AFTER_CUTOFF_CASES"] = (merged["SAP_QTY_AFTER_CUTOFF"] / valid_pcs).astype("Float64").round(2)
    merged["ORDER_DELTA_EA"] = (merged["OPERA_QTY"] - merged["SAP_QTY"]).round(0)
    merged["ORDER_DELTA_CASES"] = (merged["OPERA_CASES"] - merged["SAP_CASES"]).round(2)

    # Pass 1: Compute metrics for both Primary and Context campaigns
    camp_metrics = {}
    for camp_id, grp in merged.groupby("CAMPAIGN_ID", sort=False):
        spec_valid = bool(grp["SPEC_VALID"].iloc[0])
        pcs_per_case = float(grp["PCS_PER_CASE"].iloc[0]) if spec_valid else None
        pallet_cases = float(grp["CASES_PER_PALLET"].iloc[0]) if spec_valid else None
        mes_ea = float(grp["OPERA_QTY"].sum())
        sap_ea = float(grp["SAP_QTY"].sum())
        delta_ea = round(mes_ea - sap_ea, 0)
        orders = grp["ORDER_NUMBER"].astype(str).tolist()
        orders_short = orders[0] if len(orders) == 1 else f"{orders[0]}..{orders[-1]}({len(orders)}单)"
        mes_end = grp["MES_END_TIME"].replace("", pd.NA).dropna().max() or ""

        camp_metrics[camp_id] = {
            "camp_id": camp_id,
            "is_context": bool(grp["IS_CONTEXT_ORDER"].all()),
            "mat": str(grp["OPERA_MATERIAL"].iloc[0]),
            "spec_valid": spec_valid,
            "pcs_per_case": pcs_per_case,
            "pallet_cases": pallet_cases,
            "pallet_ea": (pcs_per_case * pallet_cases) if spec_valid else None,
            "mes_ea": mes_ea,
            "sap_ea": sap_ea,
            "delta_ea": delta_ea,
            "delta_cases": round(delta_ea / pcs_per_case, 2) if spec_valid else None,
            "orders_short": orders_short,
            "mes_end": mes_end,
            "prev_id": str(grp["PREV_SAME_MOLD_CAMP_ID"].iloc[0]) if "PREV_SAME_MOLD_CAMP_ID" in grp.columns else "",
            "next_id": str(grp["NEXT_SAME_MOLD_CAMP_ID"].iloc[0]) if "NEXT_SAME_MOLD_CAMP_ID" in grp.columns else "",
            "is_midshift_open_tail": bool(grp["IS_MIDSHIFT_OPEN_TAIL"].iloc[0]) if "IS_MIDSHIFT_OPEN_TAIL" in grp.columns else False,
        }

    # Pass 2: Evaluate ONLY Primary Campaigns (IS_CONTEXT_ORDER == False)
    camp_rows = []
    for camp_id, grp in merged.groupby("CAMPAIGN_ID", sort=False):
        cm = camp_metrics[camp_id]
        if cm["is_context"]:
            continue

        line = grp["OPERA_LINE"].iloc[0]
        mat = cm["mat"]
        mat_desc = grp["MATERIAL_DESC"].dropna().iloc[0] if grp["MATERIAL_DESC"].notna().any() else ""
        spec_valid = cm["spec_valid"]
        pcs_per_case = cm["pcs_per_case"]
        pallet_cases = cm["pallet_cases"]

        order_list = grp["ORDER_NUMBER"].astype(str).tolist()
        target_orders = grp.loc[grp["IS_TARGET_DAY_ORDER"], "ORDER_NUMBER"].astype(str).tolist()

        mes_total_ea = cm["mes_ea"]
        sap_by_cutoff_ea = cm["sap_ea"]
        sap_after_cutoff_ea = float(grp["SAP_QTY_AFTER_CUTOFF"].sum())
        delta_ea = cm["delta_ea"]

        missing_sap_orders = grp.loc[grp["MISSING_IN_SAP"], "ORDER_NUMBER"].astype(str).tolist()
        mat_mismatch_orders = grp.loc[
            (~grp["MISSING_IN_SAP"])
            & (grp["SAP_MATERIAL"].astype(str) != "")
            & (grp["OPERA_MATERIAL"].astype(str) != grp["SAP_MATERIAL"].astype(str)),
            "ORDER_NUMBER",
        ].astype(str).tolist()

        mes_start = grp["MES_START_TIME"].replace("", pd.NA).dropna().min() or ""
        mes_end = cm["mes_end"]
        sap_first_post = grp["SAP_FIRST_POSTING_DATE"].replace("", pd.NA).dropna().astype(str).min() or ""
        sap_last_post = grp["SAP_LAST_POSTING_DATE"].replace("", pd.NA).dropna().astype(str).max() or ""
        sap_last_sync = grp["SAP_LAST_SYNC_TIME_CN"].replace("", pd.NA).dropna().astype(str).max() or ""
        total_gr_docs = int(grp["GR_DOC_COUNT"].sum())

        prev_m = camp_metrics.get(cm["prev_id"]) if cm["prev_id"] else None
        next_m = camp_metrics.get(cm["next_id"]) if cm["next_id"] else None

        ctx_parts = []
        if prev_m:
            ctx_parts.append(f"前接同模 {prev_m['mat']}({prev_m['delta_cases']:+.2f}箱)" if prev_m["spec_valid"] else f"前接同模 {prev_m['mat']}")
        if next_m:
            ctx_parts.append(f"后接同模 {next_m['mat']}({next_m['delta_cases']:+.2f}箱)" if next_m["spec_valid"] else f"后接同模 {next_m['mat']}")
        elif cm["is_midshift_open_tail"] and mes_end:
            ctx_parts.append(f"班中 {mes_end[-8:]} 关单(后单在产)")
        switch_context_str = "；".join(ctx_parts) if ctx_parts else "无相邻同模切单"

        if not spec_valid:
            mes_cases = None
            sap_cases = None
            sap_after_cases = None
            delta_cases = None
            severity = "YELLOW"
            status_code = "WARN_MASTER_DATA"
            status_label = "🟡 警示: 主数据缺失"
            reason = f"物料 {mat} 未在 Product List 中维护有效包装规格（需补充每箱件数与每板箱数）"
        else:
            mes_cases = round(mes_total_ea / pcs_per_case, 2)
            sap_cases = round(sap_by_cutoff_ea / pcs_per_case, 2)
            sap_after_cases = round(sap_after_cutoff_ea / pcs_per_case, 2)
            delta_cases = cm["delta_cases"]
            delta_after_all_cases = round((mes_total_ea - (sap_by_cutoff_ea + sap_after_cutoff_ea)) / pcs_per_case, 2)

            if missing_sap_orders:
                severity = "RED"
                status_code = "ALARM_MISSING_IN_SAP"
                status_label = "🔴 异常: 订单未同步SAP"
                reason = f"存在 MES 已完工但 SAP 无记录的订单: {', '.join(missing_sap_orders)}"
            elif mat_mismatch_orders:
                severity = "RED"
                status_code = "ALARM_MATERIAL_MISMATCH"
                status_label = "🔴 异常: 物料号不一致"
                reason = f"MES 与 SAP 物料号不匹配，涉及订单: {', '.join(mat_mismatch_orders)}"
            elif delta_cases < -float_tol:
                is_switch_warn, switch_proof = _verify_order_switch_by_conservation(cm, prev_m, next_m, float_tol)
                is_underfill_warn, underfill_proof = (
                    (False, "")
                    if is_switch_warn
                    else _verify_shot_rounding_underfill(
                        grp, mes_total_ea, sap_by_cutoff_ea, pcs_per_case, pallet_cases, float_tol
                    )
                )
                if is_switch_warn:
                    severity = "YELLOW"
                    status_code = "WARN_ORDER_SWITCH"
                    status_label = "🟡 警示: 同模切单时间差"
                    reason = f"本批单品账面 MES 比 SAP 少 {abs(delta_cases):.2f} 箱（{abs(int(delta_ea)):,} 件）。{switch_proof}"
                elif is_underfill_warn:
                    severity = "YELLOW"
                    status_code = "WARN_SHOT_UNDERFILL"
                    status_label = "🟡 警示: 计模不满箱微差"
                    reason = f"本批连续 {len(order_list)} 单累计账面 MES 比 SAP 少 {abs(delta_cases):.2f} 箱（{abs(int(delta_ea)):,} 件）。{underfill_proof}"
                else:
                    severity = "RED"
                    status_code = "ALARM_SAP_GT_MES"
                    status_label = "🔴 异常: SAP收货 > MES产出"
                    ctx_hint = f"（相邻同模上下文：{switch_context_str}，联立后仍无法配平）" if (prev_m or next_m) else "（无相邻同模正向多计批次可对冲）"
                    reason = (
                        f"截至 {check_date_label} 24:00，SAP 累计比 MES 多收 {abs(delta_cases):.2f} 箱（{abs(int(delta_ea)):,} 件）{ctx_hint}，"
                        f"请重点排查重扫/贴错 HU 标签、串单收货、重包补货或 MES 断线/腔数漏计"
                    )
            elif delta_cases > pallet_cases + float_tol:
                if (
                    sap_after_cases >= (2.0 * pallet_cases - float_tol)
                    and -(pallet_cases + float_tol) <= delta_after_all_cases <= (pallet_cases + float_tol)
                ):
                    severity = "GREEN"
                    status_code = "NORMAL_LATE_MIDNIGHT_SCAN"
                    status_label = "🟢 正常 (含跨零点延迟扫码)"
                    reason = (
                        f"截至 24:00 账面余 {delta_cases:.2f} 箱，但今晨零点后该单已补扫 {sap_after_cases:.2f} 箱"
                        f"（含中班跨零点尾板及夜班交班罐），总账实相符"
                    )
                else:
                    is_switch_warn, switch_proof = _verify_order_switch_by_conservation(cm, prev_m, next_m, float_tol)
                    if is_switch_warn:
                        severity = "YELLOW"
                        status_code = "WARN_ORDER_SWITCH"
                        status_label = "🟡 警示: 同模切单时间差"
                        reason = f"本批单品账面未收货 {delta_cases:.2f} 箱（超 1 板 {int(pallet_cases)} 箱）。{switch_proof}"
                    elif sap_after_cases > 0:
                        severity = "RED"
                        status_code = "ALARM_OVER_1_PALLET"
                        status_label = "🔴 异常: 24点前未收货超1板"
                        reason = (
                            f"截至 {check_date_label} 24:00 MES 比 SAP 多 {delta_cases:.2f} 箱（超 1 板上限 {int(pallet_cases)} 箱）；"
                            f"今晨零点后该单有收货 {sap_after_cases:.2f} 箱——若今日夜班仍在续产则昨日存在漏扫/扣留整板，若零点已停机则为跨零点延迟扫码，请核查"
                        )
                    else:
                        severity = "RED"
                        status_code = "ALARM_OVER_1_PALLET"
                        status_label = "🔴 异常: 未收货超1板"
                        reason = (
                            f"截至 {check_date_label} 24:00 MES 累计比 SAP 多 {delta_cases:.2f} 箱（{int(delta_ea):,} 件），"
                            f"超出 1 板上限（{int(pallet_cases)} 箱），请排查漏扫码收货、质量扣留或报废"
                        )
            else:
                severity = "GREEN"
                status_code = "NORMAL"
                status_label = "🟢 正常 (1板容差内)"
                after_note = f"（另有今晨夜班交班罐 {sap_after_cases:.2f} 箱自动归入次日核对）" if sap_after_cases > 0 else ""
                reason = f"截至 24:00 机台未出仓交班尾数 {delta_cases:.2f} 箱，在 0 ~ {int(pallet_cases)} 箱正常范围内{after_note}"

        is_alarm = severity == "RED"
        is_warning = severity == "YELLOW"
        sev_rank = {"RED": 2, "YELLOW": 1, "GREEN": 0}[severity]

        camp_rows.append({
            "CHECK_DATE": check_date_label,
            "CAMPAIGN_ID": camp_id,
            "LINE": line,
            "MATERIAL_ID": mat,
            "MATERIAL_DESC": mat_desc,
            "ORDER_COUNT": len(order_list),
            "TARGET_DAY_ORDERS": ", ".join(target_orders),
            "ALL_CAMPAIGN_ORDERS": ", ".join(order_list),
            "SWITCH_CONTEXT": switch_context_str,
            "PCS_PER_CASE": int(pcs_per_case) if pcs_per_case else None,
            "PALLET_LIMIT_CASES": int(pallet_cases) if pallet_cases else None,
            "MES_TOTAL_CASES": mes_cases,
            "SAP_TOTAL_CASES": sap_cases,
            "SAP_AFTER_CUTOFF_CASES": sap_after_cases,
            "DELTA_CASES": delta_cases,
            "MES_TOTAL_EA": int(mes_total_ea),
            "SAP_TOTAL_EA": int(sap_by_cutoff_ea),
            "SAP_AFTER_CUTOFF_EA": int(sap_after_cutoff_ea),
            "DELTA_EA": int(delta_ea),
            "GR_DOC_COUNT": total_gr_docs,
            "BATCH_MES_START": mes_start,
            "BATCH_MES_END": mes_end,
            "SAP_FIRST_POSTING_DATE": sap_first_post,
            "SAP_LAST_POSTING_DATE": sap_last_post,
            "SAP_LAST_SYNC_TIME_CN": sap_last_sync,
            "SEVERITY": severity,
            "SEVERITY_RANK": sev_rank,
            "IS_ALARM": is_alarm,
            "IS_WARNING": is_warning,
            "STATUS_CODE": status_code,
            "STATUS_LABEL": status_label,
            "DIAGNOSIS": reason,
        })

    df_campaigns = (
        pd.DataFrame(camp_rows)
        .sort_values(["SEVERITY_RANK", "LINE", "BATCH_MES_END"], ascending=[False, True, False])
        .drop(columns=["SEVERITY_RANK"])
        .reset_index(drop=True)
    )

    # Exclude IS_CONTEXT_ORDER == True rows from exported details
    df_primary_merged = merged[~merged["IS_CONTEXT_ORDER"]].copy()
    status_map = df_campaigns.set_index("CAMPAIGN_ID")["STATUS_LABEL"].to_dict()
    df_primary_merged["CAMPAIGN_STATUS"] = df_primary_merged["CAMPAIGN_ID"].map(status_map)

    detail_cols = [
        "CAMPAIGN_ID", "CAMPAIGN_STATUS", "OPERA_LINE", "ORDER_NUMBER", "IS_TARGET_DAY_ORDER",
        "OPERA_MATERIAL", "MATERIAL_DESC", "PCS_PER_CASE", "CASES_PER_PALLET",
        "OPERA_CASES", "SAP_CASES", "SAP_AFTER_CUTOFF_CASES", "ORDER_DELTA_CASES",
        "OPERA_QTY", "SAP_QTY", "SAP_QTY_AFTER_CUTOFF", "ORDER_DELTA_EA",
        "GR_DOC_COUNT", "MES_START_TIME", "MES_END_TIME",
        "SAP_FIRST_POSTING_DATE", "SAP_LAST_POSTING_DATE", "SAP_LAST_SYNC_TIME_CN",
        "SAP_WORK_CENTER", "SAP_MATERIAL"
    ]
    df_details = df_primary_merged[detail_cols].sort_values(
        ["OPERA_LINE", "CAMPAIGN_ID", "MES_END_TIME", "ORDER_NUMBER"]
    ).reset_index(drop=True)

    return df_campaigns, df_details