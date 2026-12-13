import argparse
from datetime import datetime, timedelta
from src.config_loader import load_settings, PROJECT_ROOT
from src.master_data import load_product_packaging_specs
from src.extractors.opera_client import fetch_opera_completed_orders
from src.extractors.sap_client import fetch_sap_gr_for_orders
from src.reconciler import identify_active_campaigns, reconcile_campaigns
from src.excel_reporter import export_reconciliation_excel
from src.notifier import build_alert_email_html, send_email_smtp


def run_cli():
    parser = argparse.ArgumentParser(description="CN12 Injection Molding OPERA vs SAP Campaign Reconciliation CLI")
    parser.add_argument("--date", type=str, default=None, help="Target date YYYY-MM-DD (defaults to yesterday)")
    parser.add_argument("--send-email", action="store_true", help="Send alert email via SMTP when alarms exist")
    args = parser.parse_args()

    cfg = load_settings()
    rec_cfg = cfg["reconciliation"]

    if args.date:
        target_day = datetime.strptime(args.date, "%Y-%m-%d").date()
    else:
        target_day = (datetime.now() - timedelta(days=1)).date()

    target_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0)
    target_end = datetime(target_day.year, target_day.month, target_day.day, 23, 59, 59)
    history_start = target_start - timedelta(days=int(rec_cfg["lookback_days"]))
    date_label = target_day.strftime("%Y-%m-%d")

    print(f"[1/4] Loading packaging specs from Master Data...")
    df_specs = load_product_packaging_specs(cfg)

    print(f"[2/4] Fetching OPERA completed orders ({history_start:%Y-%m-%d} -> {target_end:%Y-%m-%d})...")
    df_opera_hist = fetch_opera_completed_orders(history_start, target_end, cfg)
    df_active = identify_active_campaigns(
        df_opera_hist,
        target_start,
        target_end,
        max_gap_hours=float(rec_cfg["max_campaign_gap_hours"]),
    )
    if df_active.empty:
        print(f"[INFO] No completed CNTBK* orders found on {date_label}.")
        return

    print(f"[3/4] Fetching SAP net GR quantities for {len(df_active)} campaign orders from Snowflake...")
    df_sap = fetch_sap_gr_for_orders(df_active["ORDER_NUMBER"].tolist(), history_start, cfg)

    print(f"[4/4] Reconciling campaigns against 1-pallet tolerance...")
    df_campaigns, df_details = reconcile_campaigns(
        df_active,
        df_sap,
        df_specs,
        check_date_label=date_label,
        float_tol=float(rec_cfg.get("float_tolerance_cases", 0.01)),
    )

    out_file = PROJECT_ROOT / "output" / f"CN12_IM_Campaign_Check_{target_day:%Y%m%d}.xlsx"
    export_reconciliation_excel(df_campaigns, df_details, out_file)

    alarms = df_campaigns[df_campaigns["IS_ALARM"]]
    print(f"\n=== SUMMARY ({date_label}) ===")
    print(f"Campaigns Checked : {len(df_campaigns)}")
    print(f"Normal (<=1 plt)  : {len(df_campaigns) - len(alarms)}")
    print(f"Alarms            : {len(alarms)}")
    print(f"Excel Report      : {out_file}")

    if not alarms.empty and args.send_email:
        subj, html = build_alert_email_html(df_campaigns, date_label)
        send_email_smtp(subj, html, cfg["email"]["recipients"], cfg, attachment_path=out_file)
        print(f"[EMAIL] Sent alert email to {cfg['email']['recipients']}")


if __name__ == "__main__":
    run_cli()
