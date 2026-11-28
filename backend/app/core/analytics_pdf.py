from io import BytesIO
from math import ceil
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.graphics.shapes import Circle, Drawing, Line, PolyLine, Rect, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import KeepTogether, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.core.analytics_export import ExportReport, KPI_FIELDS, OUTCOMES, TIME_FIELDS, ticket_rows


PRIMARY = colors.HexColor("#087a3b")
DARK = colors.HexColor("#103a26")
SECONDARY = colors.HexColor("#70bf8a")
LIGHT = colors.HexColor("#e8f5ec")
TEXT = colors.HexColor("#181d23")
MUTED = colors.HexColor("#566174")
BORDER = colors.HexColor("#e4e7eb")
FONTS = Path(__file__).with_name("report_fonts")
for weight in ("Regular", "Bold"):
    pdfmetrics.registerFont(TTFont(f"IRIS-{weight}", FONTS / f"Inter-{weight}.ttf"))


def paragraph(text, size=9, *, bold=False, color=TEXT, align=0):
    return Paragraph(escape(str(text)), ParagraphStyle(
        "report", fontName="IRIS-Bold" if bold else "IRIS-Regular", fontSize=size,
        leading=size * 1.35, textColor=color, alignment=align, splitLongWords=True,
    ))


def number(value):
    return "—" if value is None else f"{value:,}".replace(",", " ")


def period(data):
    return f"{data.from_date:%d.%m.%Y} - {data.to_date:%d.%m.%Y} (МСК)"


def grid(rows, widths, *, repeat_header=True):
    return LongTable(rows, colWidths=widths, repeatRows=int(repeat_header), hAlign="LEFT", splitInRow=1, style=[
        ("BACKGROUND", (0, 0), (-1, 0), LIGHT),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f6f9f7")]),
        ("LINEBELOW", (0, 0), (-1, 0), .5, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ])


def data_table(headers, rows, widths, numeric_from):
    return grid(
        [[paragraph(label, 8, bold=True, align=2 if index >= numeric_from else 0)
          for index, label in enumerate(headers)]] + [
            [paragraph(value, 8, align=2 if index >= numeric_from else 0) for index, value in enumerate(row)]
            for row in rows
        ], widths,
    )


def chart_text(drawing, x, y, text, *, color=MUTED, align="start"):
    drawing.add(String(x, y, text, fontName="IRIS-Regular", fontSize=7, fillColor=color, textAnchor=align))


def call_trend(data, width):
    if not data.total_calls:
        return paragraph("За выбранный период звонков нет", 8, color=MUTED)
    plot = Drawing(width, 112)
    days = data.daily
    step = ceil(max(row.total_calls for row in days) / 4)
    left = max(24, pdfmetrics.stringWidth(number(step * 4), "IRIS-Regular", 7) + 8)
    span = width - left - 5
    for tick in range(5):
        y = 25 + tick * 18
        plot.add(Line(left, y, width - 5, y, strokeColor=BORDER, strokeWidth=.5))
        chart_text(plot, left - 5, y - 2, number(tick * step), align="end")
    for label, attr, color in (("Входящие", "total_calls", PRIMARY), ("Принятые", "accepted_calls", SECONDARY)):
        points = [(left + span * (index / (len(days) - 1) if len(days) > 1 else .5),
                   25 + 72 * getattr(row, attr) / (step * 4)) for index, row in enumerate(days)]
        if len(points) > 1:
            plot.add(PolyLine(points, strokeColor=color, strokeWidth=1.5))
        else:
            plot.add(Circle(*points[0], 2.5, fillColor=color, strokeColor=None))
        x = left + (72 if attr == "accepted_calls" else 0)
        plot.add(Line(x, 5, x + 11, 5, strokeColor=color, strokeWidth=2))
        chart_text(plot, x + 16, 2, label)
    for index in sorted({0, (len(days) - 1) // 2, len(days) - 1}):
        x = left + span * (index / (len(days) - 1) if len(days) > 1 else .5)
        align = "middle" if len(days) == 1 or 0 < index < len(days) - 1 else "start" if index == 0 else "end"
        chart_text(plot, x, 13, days[index].date.strftime("%d.%m"), align=align)
    return plot


def outcome_chart(data, width):
    if not data.outcomes:
        return paragraph("За выбранный период результатов нет", 8, color=MUTED)
    plot = Drawing(width, 112)
    for index, row in enumerate(sorted(data.outcomes, key=lambda item: -item.count)):
        y = 96 - index * 20
        chart_text(plot, 0, y, OUTCOMES[row.outcome], color=TEXT)
        chart_text(plot, width, y, number(row.count), align="end")
        plot.add(Rect(0, y - 7, width, 3, fillColor=LIGHT, strokeColor=None))
        plot.add(Rect(0, y - 7, width * row.count / data.total_calls, 3, fillColor=PRIMARY, strokeColor=None))
    return plot


def draw_page(canvas, doc):
    width, height = doc.pagesize
    canvas.saveState()
    canvas.setFillColor(PRIMARY)
    canvas.roundRect(34, height - 54, 26, 26, 6, fill=1, stroke=0)
    canvas.setFillColor(colors.white)
    star = canvas.beginPath()
    star.moveTo(47, height - 32)
    star.curveTo(47, height - 37, 51, height - 41, 56, height - 41)
    star.curveTo(51, height - 41, 47, height - 45, 47, height - 50)
    star.curveTo(47, height - 45, 43, height - 41, 38, height - 41)
    star.curveTo(43, height - 41, 47, height - 37, 47, height - 32)
    canvas.drawPath(star, fill=1, stroke=0)
    canvas.setFont("IRIS-Bold", 16)
    canvas.setFillColor(DARK)
    canvas.drawString(68, height - 47, "IRIS")
    canvas.setFont("IRIS-Regular", 9)
    canvas.setFillColor(MUTED)
    canvas.drawRightString(width - 34, height - 45, "Кабинет руководителя")
    canvas.setStrokeColor(BORDER)
    canvas.line(34, 38, width - 34, 38)
    canvas.drawString(34, 24, "IRIS  /  Аналитика обслуживания")
    canvas.drawRightString(width - 34, 24, f"Страница {doc.page}")
    canvas.restoreState()


def build_pdf(report: ExportReport) -> bytes:
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, leftMargin=34, rightMargin=34, topMargin=67, bottomMargin=52,
                            title="IRIS | Аналитика обслуживания", author="IRIS")
    width = doc.width - 12
    data = report.data
    story = [paragraph("Аналитика обслуживания", 26, bold=True, color=DARK),
             paragraph(period(data), 11, color=MUTED), Spacer(1, 9),
             paragraph("Отдел · " + report.department), paragraph("Сотрудник · " + report.employee)]
    if data.comparison:
        story.append(paragraph("Сравнение с периодом " + period(data.comparison), 8, color=MUTED))
    story.append(Spacer(1, 12))

    cards = []
    for key, label in KPI_FIELDS:
        value, _, change = report.comparison(key)
        detail = paragraph(f"{change:+.1%}".replace(".", ","), 8, color=MUTED) if change is not None else Spacer(1, 11)
        cards.append([paragraph(label, 8, color=DARK), paragraph(number(value), 20, bold=True, color=PRIMARY), detail])
    story.append(grid([cards], [width / 4] * 4, repeat_header=False))
    story += [Spacer(1, 5), paragraph("  ·  ".join(
        f"{label} · {number(getattr(data, key))}" for key, label in TIME_FIELDS[1:]
    ), 8, color=MUTED), Spacer(1, 12)]

    chart_width = width * .59
    charts = Table([[
        [paragraph("Динамика звонков", 12, bold=True), call_trend(data, chart_width - 12)],
        [paragraph("Результаты звонков", 12, bold=True), outcome_chart(data, width - chart_width - 12)],
    ]], colWidths=[chart_width, width - chart_width], hAlign="LEFT", style=TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (0, 0), 0),
    ]))
    story += [charts, Spacer(1, 10)]
    heading = paragraph("Обработка обращений", 12, bold=True)
    statuses = ticket_rows(report)
    story += [KeepTogether([heading, paragraph("Текущие статусы обращений, созданных в периоде", 8, color=MUTED),
                            Spacer(1, 5), grid([
                                [[paragraph(label, 8), paragraph(number(value), 13, bold=True)] for label, value in statuses],
                            ], [width / 5] * 5, repeat_header=False)]), Spacer(1, 12)]

    department_rows = [(row.name, number(row.total_calls), number(row.total_tickets), number(row.resolved_tickets))
                       for row in report.department_rows]
    title = paragraph("Нагрузка по отделам", 12, bold=True)
    title.keepWithNext = True
    story += [title, data_table(("Отдел", "Звонки", "Создано обращений", "Закрыто в периоде"), department_rows,
                                [width * .46] + [width * .18] * 3, 1), Spacer(1, 12)]

    departments = report.department_names
    people = [(row.full_name, departments.get(row.department, row.department), number(row.accepted_calls),
               number(row.average_duration_seconds), number(row.resolved_tickets)) for row in data.employees]
    title = paragraph("Эффективность сотрудников", 12, bold=True)
    title.keepWithNext = True
    story += [title, data_table(("Сотрудник", "Отдел", "Принятые звонки", "Ср. разговор, с", "Закрыто в периоде"),
                                people, [width * .28, width * .28, width * .14, width * .14, width * .16], 2)
              if people else paragraph("За выбранный период нет активности сотрудников", 8, color=MUTED)]
    doc.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    return output.getvalue()
