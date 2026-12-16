from io import StringIO
from datetime import datetime, timedelta
import requests
import pandas as pd
from src.reconciler import find_unterminated_campaigns


def _get_windows_sspi_auth():
    try:
        from requests_negotiate_sspi import HttpNegotiateAuth
        return HttpNegotiateAuth()
    except ImportError as exc:
        raise RuntimeError(
            "requests-negotiate-sspi is required on Windows to authenticate with OPERA SSRS."
        ) from exc


def fetch_opera_completed_orders(history_start_dt: datetime, target_end_dt: datetime, cfg: dict) -> pd.DataFrame:
    """Fetch COMPLETE (State=4) production orders for CNTBK* lines in a specific date window."""
    opera_cfg = cfg["opera"]
    auth = _get_windows_sspi_auth()

    render_url = f"{opera_cfg['base_ssrs_url']}?{opera_cfg['po_report_path']}"
    render_params = {
        "STARTDATE": history_start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
        "ENDDATE": target_end_dt.strftime("%Y-%m-%dT%H:%M:%S"),
        "focusfactory": [opera_cfg.get("focus_factory", "VI")],
        "lines": opera_cfg["cntbk_line_ids"],
        "State": ["4"],          # 4 = Complete
        "collapsed": "true",
        "rs:Command": "Render",
        "rs:Format": "CSV",
    }

    resp = requests.get(
        render_url,
        params=render_params,
        auth=auth,
        timeout=opera_cfg.get("timeout_sec", 120),
    )
    resp.raise_for_status()

    raw_text = resp.content.decode("utf-8-sig", errors="replace")
    if raw_text.lstrip().startswith("<"):
        raise RuntimeError("OPERA SSRS returned an HTML page instead of CSV. Check permissions or report path.")

    df = pd.read_csv(StringIO(raw_text))
    return parse_opera_orders_df(df, target_end_dt)


def fetch_opera_campaigns_auto(
    target_start_dt: datetime,
    target_end_dt: datetime,
    cfg: dict,
    df_specs: pd.DataFrame = None,   
    chunk_days: int = 15,
    max_lookback_days: int = 90,
    progress_cb=None,
) -> tuple[pd.DataFrame, datetime]:
    """
    Automatically trace backwards in 15-day chunks until every active machine's batch
    hits either a different product SKU or a day with no order (capped at max_lookback_days).
    """
    current_start = target_start_dt - timedelta(days=chunk_days)
    min_allowed_start = target_start_dt - timedelta(days=max_lookback_days)

    if progress_cb:
        progress_cb(f"正在自动回溯 OPERA 订单 ({current_start:%Y-%m-%d} ~ {target_end_dt:%Y-%m-%d})...")

    df_accum = fetch_opera_completed_orders(current_start, target_end_dt, cfg)
    if df_accum.empty:
        return df_accum, current_start

    # 在 while 循环内调用 find_unterminated_campaigns 时把 df_specs 传进去：
    while current_start > min_allowed_start:
        unterminated = find_unterminated_campaigns(
            df_accum, target_start_dt, target_end_dt, current_start, df_specs=df_specs  # <-- 传入 df_specs
        )
        if not unterminated:
            break

        next_start = max(min_allowed_start, current_start - timedelta(days=chunk_days))
        # Overlap by 1 day to avoid boundary split, deduplicating by ORDER_NUMBER below
        slice_end = current_start + timedelta(days=1)

        if progress_cb:
            progress_cb(
                f"检测到机台 {', '.join(unterminated)} 批次超过 {(target_start_dt - current_start).days} 天仍未换单，"
                f"自动继续向前追溯至 {next_start:%Y-%m-%d}..."
            )

        df_older = fetch_opera_completed_orders(next_start, slice_end, cfg)
        if not df_older.empty:
            df_accum = (
                pd.concat([df_older, df_accum], ignore_index=True)
                .sort_values("OPERA_QTY", ascending=False)
                .drop_duplicates(subset=["ORDER_NUMBER"], keep="first")
                .reset_index(drop=True)
            )
        current_start = next_start

    return df_accum, current_start


def parse_opera_orders_df(df: pd.DataFrame, target_end_dt: datetime = None) -> pd.DataFrame:
    """Clean, validate, and aggregate raw OPERA Production Orders DataFrame at the Order grain."""
    empty_cols = [
        "ORDER_NUMBER", "OPERA_LINE", "OPERA_MATERIAL", "OPERA_QTY",
        "MES_START_DT", "MES_END_DT", "MES_START_TIME", "MES_END_TIME"
    ]
    if df is None or df.empty:
        return pd.DataFrame(columns=empty_cols)

    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    df = df.drop_duplicates()

    order_col = next((c for c in df.columns if "order" in c.lower()), None)
    line_col = next((c for c in df.columns if "line" in c.lower()), None)
    mat_col = next((c for c in df.columns if any(k in c.lower() for k in ["sku", "material", "product", "item"])), None)
    qty_col = next((c for c in df.columns if c.replace(" ", "").replace("_", "").lower() == "productioncount"), None)

    if not all([order_col, line_col, mat_col]):
        raise KeyError(f"Could not map Order/Line/Material columns from OPERA CSV: {df.columns.tolist()}")
    if not qty_col:
        raise KeyError(f"Column 'ProductionCount' not found in OPERA CSV! Columns: {df.columns.tolist()}")

    start_candidates = [c for c in df.columns if "start" in c.lower()]
    end_candidates = [
        c for c in df.columns
        if any(k in c.lower() for k in ["end", "finish", "complet"])
        and "state" not in c.lower()
        and "status" not in c.lower()
        and "count" not in c.lower()
    ]
    start_time_col = next((c for c in start_candidates if "actual" in c.lower()), start_candidates[0] if start_candidates else None)
    end_time_col = next((c for c in end_candidates if "actual" in c.lower()), end_candidates[0] if end_candidates else None)

    df = df[df[line_col].astype(str).str.strip().str.startswith("CNTBK")].copy()
    state_col = next((c for c in df.columns if "state" in c.lower() or "status" in c.lower()), None)
    if state_col:
        df = df[df[state_col].astype(str).str.strip().str.lower() == "complete"].copy()

    if df.empty:
        return pd.DataFrame(columns=empty_cols)

    df["ORDER_NUMBER"] = (
        df[order_col].astype(str).str.strip().str.replace(r"\.0$", "", regex=True).str.lstrip("0")
    )
    df["OPERA_LINE"] = df[line_col].astype(str).str.strip()
    df["OPERA_MATERIAL"] = df[mat_col].astype(str).str.strip().str.lstrip("0")
    df["OPERA_QTY"] = pd.to_numeric(df[qty_col].astype(str).str.replace(",", ""), errors="coerce").fillna(0.0)

    df["MES_START_DT"] = pd.to_datetime(df[start_time_col], errors="coerce") if start_time_col else pd.NaT
    df["MES_END_DT"] = pd.to_datetime(df[end_time_col], errors="coerce") if end_time_col else pd.NaT

    df_agg = (
        df.groupby("ORDER_NUMBER", as_index=False)
        .agg(
            OPERA_LINE=("OPERA_LINE", "first"),
            OPERA_MATERIAL=("OPERA_MATERIAL", "first"),
            OPERA_QTY=("OPERA_QTY", "sum"),
            MES_START_DT=("MES_START_DT", "min"),
            MES_END_DT=("MES_END_DT", "max"),
        )
    )

    df_agg = df_agg[df_agg["OPERA_QTY"] > 0].copy()

    if target_end_dt is not None and df_agg["MES_END_DT"].notna().any():
        df_agg = df_agg[df_agg["MES_END_DT"].isna() | (df_agg["MES_END_DT"] <= target_end_dt)].copy()

    df_agg["MES_START_TIME"] = df_agg["MES_START_DT"].dt.strftime("%Y-%m-%d %H:%M:%S").fillna("")
    df_agg["MES_END_TIME"] = df_agg["MES_END_DT"].dt.strftime("%Y-%m-%d %H:%M:%S").fillna("")
    return df_agg.reset_index(drop=True)