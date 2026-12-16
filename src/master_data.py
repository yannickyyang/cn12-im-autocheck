import re
from pathlib import Path
import pandas as pd
from src.config_loader import PROJECT_ROOT


def _normalize_mold_family(product_type: str, material_desc: str, material_id: str) -> str:
    """
    Normalize physical mold family from Product List so non-stop customer SKU switches
    on the same mold are paired accurately (e.g. generic 'Shoulder' + '35mm Shoulder' -> 'D35 Shoulder').
    """
    pt = (product_type or "").strip()
    desc = (material_desc or "").strip()
    if pt.lower() in ("", "nan"):
        return material_id
    if pt.lower() == "shoulder":
        m = re.search(r"(22|28|35|38)\s*m{1,2}", desc.lower())
        if m:
            return f"D{m.group(1)} Shoulder"
    return pt


def load_product_packaging_specs(cfg: dict, custom_file=None) -> pd.DataFrame:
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
        df["Material Description"].fillna("").astype(str).str.strip()
        if "Material Description" in df.columns
        else ""
    )
    raw_pt = (
        df["Product Type"].fillna("").astype(str).str.strip()
        if "Product Type" in df.columns
        else pd.Series([""] * len(df))
    )
    out["PRODUCT_TYPE"] = raw_pt
    out["MOLD_FAMILY"] = [
        _normalize_mold_family(pt, desc, mid)
        for pt, desc, mid in zip(raw_pt, out["MATERIAL_DESC"], out["MATERIAL_ID"])
    ]

    out["THIRD_PACKAGING"] = pd.to_numeric(df["Third Packaging"], errors="coerce")
    out["SECONDARY_PACKAGING"] = pd.to_numeric(df["Secondary Packaging"], errors="coerce")
    out["PRIMARY_PACKAGING"] = pd.to_numeric(df["Primary Packaging"], errors="coerce")

    out["PCS_PER_CASE"] = out["THIRD_PACKAGING"] * out["SECONDARY_PACKAGING"]
    out["CASES_PER_PALLET"] = out["PRIMARY_PACKAGING"]
    out["PCS_PER_PALLET"] = out["PCS_PER_CASE"] * out["CASES_PER_PALLET"]

    out["SPEC_VALID"] = (
        out["PCS_PER_CASE"].notna()
        & (out["PCS_PER_CASE"] > 1)
        & out["CASES_PER_PALLET"].notna()
        & (out["CASES_PER_PALLET"] >= 1)
    )

    out = out.drop_duplicates(subset=["MATERIAL_ID"], keep="last").reset_index(drop=True)
    return out