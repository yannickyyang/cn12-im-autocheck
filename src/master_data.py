from pathlib import Path
import pandas as pd
from src.config_loader import PROJECT_ROOT


def load_product_packaging_specs(cfg: dict, custom_file=None) -> pd.DataFrame:
    """
    Load packaging specifications from IM_Master Data ('Product List' sheet) or CSV fallback.
    Formulas:
      - PCS_PER_CASE = Third Packaging * Secondary Packaging
      - CASES_PER_PALLET = Primary Packaging (1 pallet tolerance upper bound)
    """
    rec_cfg = cfg["reconciliation"]
    sheet_name = rec_cfg.get("master_data_sheet", "Product List")

    if custom_file is not None:
        fname = getattr(custom_file, "name", str(custom_file)).lower()
        if fname.endswith((".xlsx", ".xls")):
            df = pd.read_excel(custom_file, sheet_name=sheet_name)
        else:
            df = pd.read_csv(custom_file)
    else:
        xlsx_path = PROJECT_ROOT / rec_cfg["master_data_xlsx"]
        csv_path = PROJECT_ROOT / rec_cfg["master_data_csv"]
        if xlsx_path.exists():
            df = pd.read_excel(xlsx_path, sheet_name=sheet_name)
        elif csv_path.exists():
            df = pd.read_csv(csv_path)
        else:
            raise FileNotFoundError(
                f"Master data not found at '{xlsx_path}' or '{csv_path}'. Please upload IM_Master Data.xlsx."
            )

    df.columns = [str(c).strip() for c in df.columns]

    required_cols = ["Material", "Third Packaging", "Secondary Packaging", "Primary Packaging"]
    missing = [c for c in required_cols if c not in df.columns]
    if missing:
        raise KeyError(f"Missing required columns in Product List: {missing}. Found: {df.columns.tolist()}")

    out = pd.DataFrame()
    out["MATERIAL_ID"] = df["Material"].astype(str).str.strip().str.lstrip("0")
    out["MATERIAL_DESC"] = (
        df["Material Description"].astype(str).str.strip()
        if "Material Description" in df.columns
        else ""
    )
    out["THIRD_PACKAGING"] = pd.to_numeric(df["Third Packaging"], errors="coerce")
    out["SECONDARY_PACKAGING"] = pd.to_numeric(df["Secondary Packaging"], errors="coerce")
    out["PRIMARY_PACKAGING"] = pd.to_numeric(df["Primary Packaging"], errors="coerce")

    out["PCS_PER_CASE"] = out["THIRD_PACKAGING"] * out["SECONDARY_PACKAGING"]
    out["CASES_PER_PALLET"] = out["PRIMARY_PACKAGING"]
    out["PCS_PER_PALLET"] = out["PCS_PER_CASE"] * out["CASES_PER_PALLET"]

    # Flag incomplete placeholder specs (e.g. 1 * 1 * 1)
    out["SPEC_VALID"] = (
        out["PCS_PER_CASE"].notna()
        & (out["PCS_PER_CASE"] > 1)
        & out["CASES_PER_PALLET"].notna()
        & (out["CASES_PER_PALLET"] >= 1)
    )

    out = out.drop_duplicates(subset=["MATERIAL_ID"], keep="last").reset_index(drop=True)
    return out
