from datetime import datetime, timedelta
import pandas as pd


def fetch_sap_gr_for_orders(
    order_numbers: list[str],
    earliest_dt: datetime,
    cutoff_date_str: str,
    cfg: dict,
) -> pd.DataFrame:
    """
    Query Snowflake SC_CUR tables for SAP net Goods Receipt (101 - 102) quantities,
    splitting each order's receipts by SAP Posting Date (BUDAT__POSTING_DATE):
      - SAP_QTY (<= cutoff_date_str): Pallets posted on or before Production Day D 24:00
        (strictly aligned with MES midnight order-close snapshot).
      - SAP_QTY_AFTER_CUTOFF (> cutoff_date_str): Pallets posted after midnight on D+1
        under old order HU labels (night-shift handover bin or cross-midnight delayed scan).
      - SAP_QTY_ALL: Full lifetime net GR (SAP_QTY + SAP_QTY_AFTER_CUTOFF).
    """
    import snowflake.connector

    clean_orders = sorted({str(o).strip().lstrip("0") for o in order_numbers if str(o).strip().isalnum()})
    empty_cols = [
        "ORDER_NUMBER", "SAP_WORK_CENTER", "SAP_MATERIAL",
        "SAP_QTY", "SAP_QTY_AFTER_CUTOFF", "SAP_QTY_ALL",
        "BASE_UOM", "SAP_FIRST_POSTING_DATE", "SAP_LAST_POSTING_DATE",
        "SAP_LAST_ENTRY_DATE", "SAP_LAST_SYNC_TIME_CN", "GR_DOC_COUNT"
    ]
    if not clean_orders:
        return pd.DataFrame(columns=empty_cols)

    sf_cfg = cfg["snowflake"]
    plant = sf_cfg.get("plant", "CN12")
    lookback_ts = (earliest_dt - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
    in_clause = ",".join(f"'{o}'" for o in clean_orders)

    query = f"""
    WITH imm_orders AS (
        SELECT DISTINCT
            h.AUFNR__ORDER AS RAW_ORDER_NO,
            LTRIM(h.AUFNR__ORDER, '0') AS ORDER_NUMBER,
            wc.ARBPL__WORK_CENTER AS SAP_WORK_CENTER,
            LTRIM(p.MATERIAL_ID, '0') AS SAP_MATERIAL,
            UPPER(h.SOURCE_SYSTEM) AS SOURCE_SYSTEM
        FROM SC_CUR.STG_SAP.STG_SAP_AUFK h
        JOIN SC_CUR.STG_SAP.STG_SAP_AFPO p
            ON h.AUFNR__ORDER = p.ORDER_NO
           AND UPPER(h.SOURCE_SYSTEM) = UPPER(p.SOURCE_SYSTEM)
        JOIN SC_CUR.PLANNING.DIM_ORDER_WORK_CENTER wc
            ON h.AUFNR__ORDER = wc.AUFNR__ORDER
           AND UPPER(h.SOURCE_SYSTEM) = UPPER(wc.SOURCE_SYSTEM)
        WHERE h.PLANT = '{plant}'
          AND h.ORDER_CATEGORY = '10'
          AND wc.ARBPL__WORK_CENTER LIKE 'CNTBK%'
          AND (
              h.INGESTION_TIMESTAMP >= '{lookback_ts}'
              OR LTRIM(h.AUFNR__ORDER, '0') IN ({in_clause})
          )
    ),
    gr_lines AS (
        SELECT
            AUFNR__ORDER AS RAW_ORDER_NO,
            UPPER(SOURCE_SYSTEM) AS SOURCE_SYSTEM,
            MBLNR__MATERIAL_DOCUMENT,
            MEINS__BASE_UNIT_OF_MEASURE,
            TO_DATE(BUDAT__POSTING_DATE) AS POSTING_DATE,
            CPUDT__ENTRY_DATE,
            INGESTION_TIMESTAMP,
            CASE
                WHEN BWART__MOVEMENT_TYPE = '101' THEN ABS(MENGE__QUANTITY)
                WHEN BWART__MOVEMENT_TYPE = '102' THEN -ABS(MENGE__QUANTITY)
                WHEN SHKZG__DEBIT_CREDIT_IND = 'S' THEN ABS(MENGE__QUANTITY)
                WHEN SHKZG__DEBIT_CREDIT_IND = 'H' THEN -ABS(MENGE__QUANTITY)
                ELSE 0
            END AS SIGNED_QTY
        FROM SC_CUR.STG_SAP.STG_SAP_MATDOC
        WHERE WERKS__PLANT = '{plant}'
          AND BWART__MOVEMENT_TYPE IN ('101', '102')
          AND AUFNR__ORDER IS NOT NULL
          AND AUFNR__ORDER <> ''
          AND LTRIM(AUFNR__ORDER, '0') IN ({in_clause})
    ),
    gr_summary AS (
        SELECT
            RAW_ORDER_NO,
            SOURCE_SYSTEM,
            SUM(CASE WHEN POSTING_DATE <= TO_DATE('{cutoff_date_str}') THEN SIGNED_QTY ELSE 0 END) AS SAP_QTY,
            SUM(CASE WHEN POSTING_DATE > TO_DATE('{cutoff_date_str}') THEN SIGNED_QTY ELSE 0 END) AS SAP_QTY_AFTER_CUTOFF,
            SUM(SIGNED_QTY) AS SAP_QTY_ALL,
            MAX(MEINS__BASE_UNIT_OF_MEASURE) AS BASE_UOM,
            MIN(POSTING_DATE) AS SAP_FIRST_POSTING_DATE,
            MAX(POSTING_DATE) AS SAP_LAST_POSTING_DATE,
            MAX(CPUDT__ENTRY_DATE) AS SAP_LAST_ENTRY_DATE,
            TO_VARCHAR(
                CONVERT_TIMEZONE('Asia/Shanghai', MAX(INGESTION_TIMESTAMP)),
                'YYYY-MM-DD HH24:MI:SS'
            ) AS SAP_LAST_SYNC_TIME_CN,
            COUNT(DISTINCT CASE WHEN POSTING_DATE <= TO_DATE('{cutoff_date_str}') THEN MBLNR__MATERIAL_DOCUMENT END) AS GR_DOC_COUNT
        FROM gr_lines
        GROUP BY RAW_ORDER_NO, SOURCE_SYSTEM
    )
    SELECT
        o.ORDER_NUMBER,
        o.SAP_WORK_CENTER,
        o.SAP_MATERIAL,
        COALESCE(g.SAP_QTY, 0) AS SAP_QTY,
        COALESCE(g.SAP_QTY_AFTER_CUTOFF, 0) AS SAP_QTY_AFTER_CUTOFF,
        COALESCE(g.SAP_QTY_ALL, 0) AS SAP_QTY_ALL,
        COALESCE(g.BASE_UOM, 'EA') AS BASE_UOM,
        g.SAP_FIRST_POSTING_DATE,
        g.SAP_LAST_POSTING_DATE,
        g.SAP_LAST_ENTRY_DATE,
        g.SAP_LAST_SYNC_TIME_CN,
        COALESCE(g.GR_DOC_COUNT, 0) AS GR_DOC_COUNT
    FROM imm_orders o
    LEFT JOIN gr_summary g
        ON o.RAW_ORDER_NO = g.RAW_ORDER_NO
       AND o.SOURCE_SYSTEM = g.SOURCE_SYSTEM
    WHERE o.ORDER_NUMBER IN ({in_clause})
    ORDER BY o.SAP_WORK_CENTER, o.ORDER_NUMBER;
    """

    conn_params = {
        "account": sf_cfg["account"],
        "user": sf_cfg["user"],
        "authenticator": sf_cfg.get("authenticator", "externalbrowser"),
        "warehouse": sf_cfg["warehouse"],
        "database": sf_cfg["database"],
        "schema": sf_cfg["schema"],
        "role": sf_cfg["role"],
    }

    conn = snowflake.connector.connect(**conn_params)
    try:
        cur = conn.cursor()
        cur.execute(query)
        rows = cur.fetchall()
        cols = [desc[0] for desc in cur.description]
        df_sap = pd.DataFrame(rows, columns=cols)
    finally:
        conn.close()

    return standardize_sap_df(df_sap)


def standardize_sap_df(df_sap: pd.DataFrame) -> pd.DataFrame:
    """Standardize SAP DataFrame columns (supports both live Snowflake output and local CSV test files)."""
    empty_cols = [
        "ORDER_NUMBER", "SAP_WORK_CENTER", "SAP_MATERIAL",
        "SAP_QTY", "SAP_QTY_AFTER_CUTOFF", "SAP_QTY_ALL",
        "BASE_UOM", "SAP_FIRST_POSTING_DATE", "SAP_LAST_POSTING_DATE",
        "SAP_LAST_ENTRY_DATE", "SAP_LAST_SYNC_TIME_CN", "GR_DOC_COUNT"
    ]
    if df_sap is None or df_sap.empty:
        return pd.DataFrame(columns=empty_cols)

    df = df_sap.copy()
    rename_map = {
        "WORK_CENTER": "SAP_WORK_CENTER",
        "MATERIAL_ID": "SAP_MATERIAL",
        "SAP_NET_GR_QTY": "SAP_QTY",
        "FIRST_POSTING_DATE": "SAP_FIRST_POSTING_DATE",
        "LAST_POSTING_DATE": "SAP_LAST_POSTING_DATE",
    }
    df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns and v not in df.columns})

    if "SAP_QTY_AFTER_CUTOFF" not in df.columns:
        df["SAP_QTY_AFTER_CUTOFF"] = 0.0
    if "SAP_QTY_ALL" not in df.columns and "SAP_QTY" in df.columns:
        df["SAP_QTY_ALL"] = (
            pd.to_numeric(df["SAP_QTY"], errors="coerce").fillna(0.0)
            + pd.to_numeric(df["SAP_QTY_AFTER_CUTOFF"], errors="coerce").fillna(0.0)
        )

    for col in empty_cols:
        if col not in df.columns:
            df[col] = 0 if col in ("SAP_QTY", "SAP_QTY_AFTER_CUTOFF", "SAP_QTY_ALL", "GR_DOC_COUNT") else ""

    df["ORDER_NUMBER"] = (
        df["ORDER_NUMBER"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True).str.lstrip("0")
    )
    df["SAP_QTY"] = pd.to_numeric(df["SAP_QTY"], errors="coerce").fillna(0.0)
    df["SAP_QTY_AFTER_CUTOFF"] = pd.to_numeric(df["SAP_QTY_AFTER_CUTOFF"], errors="coerce").fillna(0.0)
    df["SAP_QTY_ALL"] = pd.to_numeric(df["SAP_QTY_ALL"], errors="coerce").fillna(0.0)
    df["GR_DOC_COUNT"] = pd.to_numeric(df["GR_DOC_COUNT"], errors="coerce").fillna(0).astype(int)

    df_agg = (
        df.groupby("ORDER_NUMBER", as_index=False)
        .agg(
            SAP_WORK_CENTER=("SAP_WORK_CENTER", "first"),
            SAP_MATERIAL=("SAP_MATERIAL", "first"),
            SAP_QTY=("SAP_QTY", "max"),
            SAP_QTY_AFTER_CUTOFF=("SAP_QTY_AFTER_CUTOFF", "max"),
            SAP_QTY_ALL=("SAP_QTY_ALL", "max"),
            BASE_UOM=("BASE_UOM", "first"),
            SAP_FIRST_POSTING_DATE=("SAP_FIRST_POSTING_DATE", "min"),
            SAP_LAST_POSTING_DATE=("SAP_LAST_POSTING_DATE", "max"),
            SAP_LAST_ENTRY_DATE=("SAP_LAST_ENTRY_DATE", "max"),
            SAP_LAST_SYNC_TIME_CN=("SAP_LAST_SYNC_TIME_CN", "max"),
            GR_DOC_COUNT=("GR_DOC_COUNT", "max"),
        )
    )
    return df_agg