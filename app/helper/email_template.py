HEADER_LOGO_URL = "https://d2m6ddk1wudw4z.cloudfront.net/vehicles/186/9a505809-7f7b-440f-b80a-96e6edc9d4f0.png"


def render_email_template(content_html: str, title: str, subtitle: str = "") -> str:
    """Wrap email content in a formal, industry-standard transactional email layout."""
    subtitle_html = (
        f'<p style="margin: 6px 0 0 0; font-size: 14px; color: #64748b; line-height: 1.5; font-weight: 400;">{subtitle}</p>'
        if subtitle
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title}</title>
    <style>
        body {{
            margin: 0;
            padding: 0;
            background-color: #f6f8fa;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
            color: #1e293b;
            -webkit-font-smoothing: antialiased;
        }}
        table {{
            border-collapse: collapse;
        }}
        .content p {{
            margin: 0 0 16px 0;
            font-size: 14px;
            line-height: 1.65;
            color: #334155;
        }}
        .content p:last-child {{
            margin-bottom: 0;
        }}
        .info-card {{
            background-color: #f1f5f9;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 20px 24px;
            margin: 24px 0;
        }}
        .info-row {{
            padding: 6px 0;
            font-size: 14px;
            line-height: 1.5;
            font-weight: 500;
            color: #0f172a;
        }}
        .info-label {{
            display: inline-block;
            width: 135px;
            font-weight: 400;
            color: #475569;
            vertical-align: middle;
        }}
        .button {{
            display: inline-block;
            background-color: #0f172a;
            color: #ffffff !important;
            padding: 11px 24px;
            text-decoration: none;
            border-radius: 6px;
            font-weight: 600;
            font-size: 13px;
            letter-spacing: 0.1px;
        }}
        .status-chip {{
            display: inline-block;
            padding: 4px 12px;
            border-radius: 9999px;
            font-size: 11px;
            font-weight: 600;
            letter-spacing: 0.4px;
            text-transform: uppercase;
            line-height: 1.2;
        }}
        .status-pending {{
            background-color: #fef3c7;
            color: #92400e;
        }}
        .status-approved {{
            background-color: #d1fae5;
            color: #065f46;
        }}
        .status-rejected {{
            background-color: #ffe4e6;
            color: #9f1239;
        }}
    </style>
</head>
<body style="margin: 0; padding: 0; background-color: #f6f8fa;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color: #f6f8fa; padding: 40px 16px;">
        <tr>
            <td align="center">
                <!-- Main Card -->
                <table role="presentation" width="580" cellpadding="0" cellspacing="0" border="0" style="max-width: 580px; width: 100%; background-color: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden;">
                    <!-- Header Bar -->
                    <tr>
                        <td style="padding: 24px 36px; border-bottom: 1px solid #e2e8f0; background-color: #ffffff;">
                            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                                <tr>
                                    <td align="left" valign="middle">
                                        <img src="{HEADER_LOGO_URL}" alt="FairPAY Tech Works" width="136" style="display: block; width: 136px; max-width: 100%; height: auto; border: 0;" />
                                    </td>
                                    <td align="right" valign="middle" style="font-size: 11px; font-weight: 600; color: #94a3b8; letter-spacing: 0.8px; text-transform: uppercase;">
                                        HR Portal
                                    </td>
                                </tr>
                            </table>
                        </td>
                    </tr>
                    <!-- Title -->
                    <tr>
                        <td style="padding: 32px 36px 8px 36px;">
                            <h1 style="margin: 0; font-size: 20px; font-weight: 600; color: #0f172a; line-height: 1.35; letter-spacing: -0.2px;">{title}</h1>
                            {subtitle_html}
                        </td>
                    </tr>
                    <!-- Body -->
                    <tr>
                        <td class="content" style="padding: 16px 36px 32px 36px; font-size: 14px; line-height: 1.65; color: #334155;">
                            {content_html}
                        </td>
                    </tr>
                </table>

                <!-- Quiet Formal Footer Outside Card -->
                <table role="presentation" width="580" cellpadding="0" cellspacing="0" border="0" style="max-width: 580px; width: 100%; margin-top: 20px;">
                    <tr>
                        <td align="center" style="padding: 0 16px;">
                            <p style="margin: 0 0 4px 0; font-size: 12px; color: #64748b; font-weight: 500;">
                                FairPAY Tech Works India Private Limited
                            </p>
                            <p style="margin: 0; font-size: 11px; color: #94a3b8; line-height: 1.5;">
                                This is an automated system notification. Please do not reply directly to this email.
                            </p>
                        </td>
                    </tr>
                </table>
            </td>
        </tr>
    </table>
</body>
</html>"""
