from pathlib import Path
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
import pandas as pd


def build_alert_email_html(df_campaigns: pd.DataFrame, check_date_label: str) -> tuple[str, str]:
    """Build email subject and rich HTML table body for abnormal campaigns."""
    df_alarms = df_campaigns[df_campaigns["IS_ALARM"]].copy()
    total_cnt = len(df_campaigns)
    alarm_cnt = len(df_alarms)

    subject = f"[注塑产量核对预警] CN12 OPERA vs SAP 批次差异提醒 - {check_date_label} ({alarm_cnt} 个异常批次)"

    rows_html = ""
    for _, r in df_alarms.iterrows():
        delta_str = f"{r['DELTA_CASES']:.2f} 箱" if pd.notna(r["DELTA_CASES"]) else "N/A"
        limit_str = f"0 ~ {int(r['PALLET_LIMIT_CASES'])} 箱" if pd.notna(r["PALLET_LIMIT_CASES"]) else "未维护"
        mes_str = f"{r['MES_TOTAL_CASES']:.2f} 箱 ({r['MES_TOTAL_EA']:,} EA)" if pd.notna(r["MES_TOTAL_CASES"]) else f"{r['MES_TOTAL_EA']:,} EA"
        sap_str = f"{r['SAP_TOTAL_CASES']:.2f} 箱 ({r['SAP_TOTAL_EA']:,} EA)" if pd.notna(r["SAP_TOTAL_CASES"]) else f"{r['SAP_TOTAL_EA']:,} EA"

        rows_html += f"""
        <tr>
            <td style="padding:8px;border:1px solid #cbd5e1;font-weight:bold;">{r['LINE']}</td>
            <td style="padding:8px;border:1px solid #cbd5e1;">{r['MATERIAL_ID']}<br><span style="color:#64748b;font-size:11px;">{r['MATERIAL_DESC']}</span></td>
            <td style="padding:8px;border:1px solid #cbd5e1;background:#fee2e2;color:#991b1b;font-weight:bold;">{r['STATUS_LABEL']}</td>
            <td style="padding:8px;border:1px solid #cbd5e1;text-align:right;">{mes_str}</td>
            <td style="padding:8px;border:1px solid #cbd5e1;text-align:right;">{sap_str}</td>
            <td style="padding:8px;border:1px solid #cbd5e1;text-align:right;font-weight:bold;color:#b91c1c;">{delta_str}</td>
            <td style="padding:8px;border:1px solid #cbd5e1;text-align:center;">{limit_str}</td>
            <td style="padding:8px;border:1px solid #cbd5e1;font-size:12px;">{r['ALL_CAMPAIGN_ORDERS']}<br><span style="color:#64748b;">({r['BATCH_MES_START']} ~ {r['BATCH_MES_END']})</span></td>
            <td style="padding:8px;border:1px solid #cbd5e1;font-size:12px;">{r['DIAGNOSIS']}</td>
        </tr>
        """

    html_body = f"""
    <html>
    <body style="font-family:'Microsoft YaHei',Arial,sans-serif;font-size:13px;color:#1e293b;line-height:1.5;">
        <div style="border-left:4px solid #dc2626;padding-left:12px;margin-bottom:16px;">
            <h3 style="margin:0;color:#b91c1c;">CN12 注塑车间 OPERA MES vs. SAP 连续批次产量核对预警 ({check_date_label})</h3>
            <p style="margin:4px 0 0 0;color:#475569;">
                本次共核对 <b>{total_cnt}</b> 个产品连续生产批次，其中 <b style="color:#16a34a;">{total_cnt - alarm_cnt}</b> 个批次在 1 板正常交接容差内，
                发现 <b style="color:#dc2626;">{alarm_cnt}</b> 个异常批次需跟进核查：
            </p>
        </div>
        <table style="border-collapse:collapse;width:100%;font-size:12.5px;">
            <thead>
                <tr style="background:#1f3a5f;color:#ffffff;">
                    <th style="padding:8px;border:1px solid #cbd5e1;">机台</th>
                    <th style="padding:8px;border:1px solid #cbd5e1;">物料</th>
                    <th style="padding:8px;border:1px solid #cbd5e1;">状态</th>
                    <th style="padding:8px;border:1px solid #cbd5e1;">MES累计产出</th>
                    <th style="padding:8px;border:1px solid #cbd5e1;">SAP累计收货</th>
                    <th style="padding:8px;border:1px solid #cbd5e1;">累计差异</th>
                    <th style="padding:8px;border:1px solid #cbd5e1;">正常尾数范围</th>
                    <th style="padding:8px;border:1px solid #cbd5e1;">本批包含订单 &amp; 周期</th>
                    <th style="padding:8px;border:1px solid #cbd5e1;">排查建议</th>
                </tr>
            </thead>
            <tbody>
                {rows_html}
            </tbody>
        </table>
        <p style="margin-top:16px;color:#475569;font-size:12px;">
            * 判定标准：按同机台同产品连续生产订单汇总比对；每箱件数 = Third × Secondary Packaging，正常交接尾数范围为 0 ≤ (MES箱数 - SAP箱数) ≤ Primary Packaging (1板箱数)。<br>
            * 完整批次汇总及逐单溯源明细请查收附件 Excel 报告。
        </p>
    </body>
    </html>
    """
    return subject, html_body


def send_email_smtp(
    subject: str,
    html_body: str,
    recipients: list[str],
    cfg: dict,
    attachment_path: str | Path = None,
) -> None:
    email_cfg = cfg["email"]
    clean_recipients = [r.strip() for r in recipients if r and r.strip()]
    if not clean_recipients:
        raise ValueError("收件人邮箱列表为空，请至少填写一个收件人邮箱。")

    msg = MIMEMultipart()
    msg["From"] = email_cfg["sender"]
    msg["To"] = ", ".join(clean_recipients)
    msg["Subject"] = subject
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    if attachment_path and Path(attachment_path).exists():
        att_file = Path(attachment_path)
        with open(att_file, "rb") as f:
            part = MIMEApplication(f.read(), Name=att_file.name)
        part["Content-Disposition"] = f'attachment; filename="{att_file.name}"'
        msg.attach(part)

    with smtplib.SMTP(email_cfg["smtp_server"], int(email_cfg["smtp_port"]), timeout=30) as server:
        server.sendmail(email_cfg["sender"], clean_recipients, msg.as_string())
