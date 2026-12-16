import argparse
from datetime import datetime, timedelta
from src.config_loader import load_settings, PROJECT_ROOT
from src.master_data import load_product_packaging_specs
from src.extractors.opera_client import fetch_opera_campaigns_auto
from src.extractors.sap_client import fetch_sap_gr_for_orders
from src.reconciler import identify_active_campaigns, reconcile_campaigns
from src.excel_reporter import export_reconciliation_excel
from src.notifier import build_alert_email_html, send_email_smtp


def run_cli():
    parser = argparse.ArgumentParser(description="CN12 Injection Molding OPERA vs SAP Midnight-Aligned Campaign Check CLI")
    parser.add_argument("--date", type=str, default=None, help="Target production date YYYY-MM-DD (defaults to yesterday)")
    parser.add_argument("--send-email", action="store_true", help="Send alert email via SMTP when alarms exist")
    args = parser.parse_args()

    cfg = load_settings()
    rec_cfg = cfg["reconciliation"]

    target_day = (
        datetime.strptime(args.date, "%Y-%m-%d").date()
        if args.date
        else (datetime.now() - timedelta(days=1)).date()
    )
    target_start = datetime(target_day.year, target_day.month, target_day.day, 4, 0, 0)
    next_day = target_day + timedelta(days=1)
    target_end = datetime(next_day.year, next_day.month, next_day.day, 4, 0, 0)
    date_label = target_day.strftime("%Y-%m-%d")

    print("[1/4] Loading packaging specs from Master Data...")
    df_specs = load_product_packaging_specs(cfg)

    print(f"[2/4] Auto-tracing OPERA contiguous campaigns for production day {date_label}...")
    df_opera_hist, earliest_dt = fetch_opera_campaigns_auto(
        target_start, target_end, cfg, df_specs=df_specs, progress_cb=print
    )
    df_active = identify_active_campaigns(
        df_opera_hist, target_start, target_end, df_specs=df_specs
    )
    if df_active.empty:
        print(f"[INFO] No completed CNTBK* orders found for production day {date_label}.")
        return

    print(f"[3/4] Fetching SAP net GR quantities (BUDAT <= {date_label}) for {len(df_active)} campaign orders...")
    df_sap = fetch_sap_gr_for_orders(
        df_active["ORDER_NUMBER"].tolist(),
        earliest_dt,
        cutoff_date_str=date_label,
        cfg=cfg,
    )

    print("[4/4] Reconciling campaigns against 1-pallet midnight handover tolerance...")
    df_campaigns, df_details = reconcile_campaigns(
        df_active,
        df_sap,
        df_specs,
        check_date_label=date_label,
        float_tol=float(rec_cfg.get("float_tolerance_cases", 0.01)),
    )

    out_file = PROJECT_ROOT / "output" / f"CN12_IM_Campaign_Check_{target_day:%Y%m%d}.xlsx"
    export_reconciliation_excel(df_campaigns, df_details, out_file)

    reds = df_campaigns[df_campaigns["IS_ALARM"]]
    yellows = df_campaigns[df_campaigns["IS_WARNING"]]
    greens = len(df_campaigns) - len(reds) - len(yellows)

    print(f"\n=== SUMMARY ({date_label}) ===")
    print(f"Campaigns Checked : {len(df_campaigns)}")
    print(f"🟢 Normal (0~1 plt): {greens}")
    print(f"🟡 Yellow Warning : {len(yellows)}")
    print(f"🔴 Red Alarm      : {len(reds)}")
    print(f"Excel Report      : {out_file}")

    if not reds.empty and args.send_email:
        subj, html = build_alert_email_html(df_campaigns, date_label)
        send_email_smtp(subj, html, cfg["email"]["recipients"], cfg, attachment_path=out_file)
        print(f"[EMAIL] Sent alert email to {cfg['email']['recipients']}")


if __name__ == "__main__":
    run_cli()