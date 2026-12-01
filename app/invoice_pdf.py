"""Invoice / credit note -> PDF (reportlab, same look as the quote and order PDFs)."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape

INK = colors.HexColor("#17191C")
MUTED = colors.HexColor("#70757C")
ORANGE = colors.HexColor("#E3783E")
GREEN = colors.HexColor("#247A52")
LINE = colors.HexColor("#DFE2E4")
SURFACE = colors.HexColor("#F4F5F5")


def _cash(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        f = 0.0
    return f"-£{abs(f):,.2f}" if f < 0 else f"£{f:,.2f}"


def _num(v) -> str:
    return f"{float(v):,.3f}".rstrip("0").rstrip(".")


def _date(d) -> str:
    return f"{d.day} {d.strftime('%B %Y')}" if d else "—"


def _p(text) -> str:
    return escape(str(text or "")).replace("\n", "<br/>")


def generate_invoice_pdf(invoice, settings: dict, logo_path: Path | None) -> bytes:
    buf = BytesIO()
    is_credit = invoice.kind == "Credit note"
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=16 * mm, bottomMargin=16 * mm, leftMargin=16 * mm,
                            rightMargin=16 * mm, title=f"{invoice.kind} {invoice.invoice_number}")
    st = getSampleStyleSheet()
    small = ParagraphStyle("s", parent=st["Normal"], textColor=MUTED, fontSize=8, leading=12)
    body = ParagraphStyle("b", parent=st["Normal"], textColor=INK, fontSize=9, leading=13)
    bold = ParagraphStyle("bb", parent=body, fontName="Helvetica-Bold")
    head = ParagraphStyle("h", parent=st["Normal"], textColor=colors.white, fontSize=8.5, fontName="Helvetica-Bold")
    right = ParagraphStyle("r", parent=body, alignment=2)
    title = ParagraphStyle("t", parent=st["Title"], textColor=colors.white, fontSize=15, fontName="Helvetica-Bold", alignment=1)
    meta = ParagraphStyle("m", parent=st["Normal"], textColor=colors.white, fontSize=8.5, alignment=1)
    story = []

    logo = Image(str(logo_path), width=42 * mm, height=18 * mm, kind="proportional") if logo_path and logo_path.exists() else ""
    company = "<br/>".join(_p(x) for x in [settings["company_name"], settings["company_address"], settings["company_phone"],
                                            settings["company_email"], "VAT: " + settings["company_vat"],
                                            "Company no: " + settings["company_number"]] if x)
    label = "CREDIT NOTE" if is_credit else "INVOICE"
    box = Table([[Paragraph(label, title)], [Paragraph(f"Number: <b>{_p(invoice.invoice_number)}</b>", meta)],
                 [Paragraph(f"Date: <b>{_date(invoice.issue_date)}</b>", meta)],
                 [Paragraph(f"Due: <b>{_date(invoice.due_date)}</b>", meta)]], colWidths=[62 * mm])
    box.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), INK), ("TOPPADDING", (0, 0), (-1, 0), 8),
                             ("BOTTOMPADDING", (0, 0), (-1, 0), 4), ("TOPPADDING", (0, 1), (-1, -1), 2),
                             ("BOTTOMPADDING", (0, 1), (-1, -1), 2)]))
    header = Table([[logo, Paragraph(company, small), box]], colWidths=[46 * mm, 82 * mm, 62 * mm])
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, 0), 1.5, ORANGE),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    story += [header, Spacer(1, 6 * mm)]

    c, o = invoice.customer, invoice.order
    addr = ", ".join(x for x in [c.address_1, c.address_2, c.town, c.postcode] if x)
    bill = Paragraph(f"<b>Bill to</b><br/>{_p(c.display_name)}<br/>{_p(addr)}", body)
    ref = Paragraph(f"<b>Job</b><br/>{_p(o.project)}<br/>{_p(o.site_address)}<br/>Order ref: {_p(o.order_number)}", body)
    story += [Table([[bill, ref]], colWidths=[92 * mm, 92 * mm], style=[("VALIGN", (0, 0), (-1, -1), "TOP")]), Spacer(1, 6 * mm)]

    rows = [[Paragraph(h, head) for h in ("Description", "Qty", "Unit", "Unit price", "Line total")]]
    for l in invoice.lines:
        rows.append([Paragraph(_p(l.description), body), Paragraph(_num(l.quantity), right), Paragraph(_p(l.unit), body),
                     Paragraph(_cash(l.unit_price), right), Paragraph(f"<b>{_cash(l.line_total)}</b>", right)])
    t = Table(rows, colWidths=[82 * mm, 20 * mm, 18 * mm, 30 * mm, 34 * mm], repeatRows=1)
    ts = [("BACKGROUND", (0, 0), (-1, 0), INK), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
          ("LINEBELOW", (0, 0), (-1, -2), 0.5, LINE)]
    ts += [("BACKGROUND", (0, i), (-1, i), SURFACE) for i in range(2, len(rows), 2)]
    t.setStyle(TableStyle(ts))
    story += [t, Spacer(1, 5 * mm)]

    tot = Table([["Subtotal", _cash(invoice.subtotal)], [f"VAT at {_num(invoice.tax_rate)}%", _cash(invoice.tax_total)],
                 [("Credit total" if is_credit else "Total due"), _cash(invoice.total)]], colWidths=[45 * mm, 32 * mm], hAlign="RIGHT")
    tot.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 9), ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
                             ("LINEBELOW", (0, 0), (-1, 1), 0.5, LINE), ("BACKGROUND", (0, 2), (0, 2), ORANGE),
                             ("TEXTCOLOR", (0, 2), (0, 2), colors.white), ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
                             ("BOX", (1, 2), (1, 2), 1, ORANGE), ("TOPPADDING", (0, 0), (-1, -1), 4),
                             ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    story += [tot, Spacer(1, 6 * mm)]

    if invoice.status == "Paid":
        story += [Paragraph("<font color='#247A52'><b>PAID — thank you</b></font>", ParagraphStyle("paid", parent=body, fontSize=13, alignment=2)),
                  Spacer(1, 4 * mm)]
    if not is_credit:
        pay = (f"<b>Pay by bank transfer</b><br/>Account name: {_p(settings['bank_account_name'])}<br/>Bank: {_p(settings['bank_name'])}<br/>"
               f"Sort code: <b>{_p(settings['bank_sort_code'])}</b> &nbsp; Account number: <b>{_p(settings['bank_account_number'])}</b><br/>"
               f"Reference: <b>{_p(invoice.invoice_number)}</b>")
        story.append(Table([[Paragraph(pay, body)]], colWidths=[100 * mm], style=[("BOX", (0, 0), (-1, -1), 0.5, LINE),
                                                                               ("BACKGROUND", (0, 0), (-1, -1), SURFACE),
                                                                               ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
        story.append(Spacer(1, 4 * mm))
    if invoice.notes:
        story += [Paragraph("<b>Notes</b><br/>" + _p(invoice.notes), body), Spacer(1, 3 * mm)]
    if settings.get("invoice_footer"):
        story.append(Paragraph(_p(settings["invoice_footer"]), small))
    doc.build(story)
    return buf.getvalue()
