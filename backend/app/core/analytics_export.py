import csv
from dataclasses import dataclass
from datetime import date
from io import BytesIO, StringIO
from typing import TYPE_CHECKING, Literal

from xlsxwriter import Workbook

from app.core.schemas import CallOutcome

if TYPE_CHECKING:
    from app.api.manager import CompanyAnalytics


ExportFormat = Literal["xlsx", "pdf", "csv"]

COUNT_FIELDS = (
    ("total_calls", "Всего звонков"),
    ("accepted_calls", "Принятые звонки"),
    ("abandoned_calls", "Пропущенные звонки"),
    ("total_tickets", "Создано обращений"),
    ("resolved_tickets", "Закрыто в периоде"),
)
TIME_FIELDS = (
    ("average_answer_seconds", "Среднее время ответа, с"),
    ("average_duration_seconds", "Средняя длительность разговора, с"),
    ("average_wait_seconds", "Среднее ожидание обращения, с"),
)
KPI_FIELDS = (COUNT_FIELDS[0], COUNT_FIELDS[1], TIME_FIELDS[0], COUNT_FIELDS[2])
OUTCOMES = {
    CallOutcome.ANSWERED: "Консультация",
    CallOutcome.TICKET_CREATED: "Создано обращение",
    CallOutcome.UNRESOLVED: "Не решено",
    CallOutcome.NO_CONFIRMATION: "Без подтверждения",
    CallOutcome.UNKNOWN: "Результат не указан",
}


@dataclass(frozen=True)
class ExportReport:
    data: "CompanyAnalytics"
    department: str
    employee: str

    @property
    def filters(self):
        return [
            ("Начало периода (МСК)", self.data.from_date),
            ("Конец периода (МСК)", self.data.to_date),
            ("Отдел", self.department),
            ("Сотрудник", self.employee),
        ]

    @property
    def department_names(self):
        return {row.code: row.name for row in self.data.departments} | {
            row.department: row.name for row in self.data.by_department
        }

    @property
    def department_rows(self):
        return sorted(self.data.by_department, key=lambda row: (-row.total_calls, -row.total_tickets, row.name))

    def comparison(self, field):
        current = getattr(self.data, field)
        comparison = self.data.comparison
        return (current, comparison.previous[field], comparison.change[field]) if comparison else (current, None, None)


def ticket_rows(report: ExportReport):
    processing = report.data.ticket_processing
    return [
        ("Создано обращений", report.data.total_tickets),
        ("В работе", processing.in_progress),
        ("Закрыто", processing.closed),
        ("Ожидает", processing.queued),
        ("Среднее время обработки, с", processing.average_processing_seconds),
    ]


def values(item, fields):
    return tuple(getattr(item, key) for key, _ in fields)


@dataclass(frozen=True)
class ReportTable:
    title: str
    headers: tuple[str, ...]
    rows: list[tuple]
    keys: int = 0


def report_tables(report: ExportReport):
    data = report.data
    departments = report.department_names
    fields = COUNT_FIELDS + TIME_FIELDS
    filters = report.filters
    if data.comparison:
        filters += [("Начало сравнения (МСК)", data.comparison.from_date),
                    ("Конец сравнения (МСК)", data.comparison.to_date)]
    return [
        ReportTable("Фильтры", ("Параметр", "Значение"), filters, 1),
        ReportTable("Показатели", ("Показатель", "Значение", "Предыдущий период", "Изменение"), [
            (label, *report.comparison(key)) if (key, label) in KPI_FIELDS else (label, getattr(data, key), None, None)
            for key, label in fields
        ], 1),
        ReportTable("Динамика по дням", ("Дата (МСК)", *(label for _, label in COUNT_FIELDS)), [
            (row.date, *values(row, COUNT_FIELDS)) for row in data.daily
        ], 1),
        ReportTable("Исходы звонков", ("Результат", "Код результата", "Количество"), [
            (OUTCOMES[row.outcome], row.outcome.value, row.count) for row in data.outcomes
        ], 2),
        ReportTable("Статусы обращений", ("Показатель (созданы в периоде)", "Значение"), ticket_rows(report), 1),
        ReportTable("Сотрудники", ("Сотрудник", "ID сотрудника", "Отдел", COUNT_FIELDS[1][1], TIME_FIELDS[1][1],
                                    COUNT_FIELDS[4][1]), [
            (row.full_name, row.id, departments.get(row.department, row.department),
             row.accepted_calls, row.average_duration_seconds, row.resolved_tickets)
            for row in data.employees
        ], 3),
        ReportTable("Нагрузка по отделам", ("Отдел", "Код отдела", *(label for _, label in fields)), [
            (row.name, row.department, *values(row, fields)) for row in report.department_rows
        ], 2),
    ]


def render_xlsx(report: ExportReport) -> bytes:
    stream = BytesIO()
    with Workbook(stream, {"strings_to_formulas": False, "strings_to_urls": False}) as workbook:
        workbook.set_properties({"title": "IRIS | Аналитика обслуживания", "company": "IRIS"})
        title = workbook.add_format({"font_size": 16, "bold": True, "font_color": "#087A3B"})
        header = workbook.add_format({"bold": True, "font_color": "white", "bg_color": "#087A3B"})
        day = workbook.add_format({"num_format": "dd.mm.yyyy"})
        percent = workbook.add_format({"num_format": "+0.0%;-0.0%;0.0%"})
        for table in report_tables(report):
            sheet = workbook.add_worksheet(table.title)
            sheet.hide_gridlines(2)
            sheet.set_tab_color("#087A3B")
            sheet.write(0, 0, "IRIS | " + table.title, title)
            sheet.set_row(0, 26)
            sheet.freeze_panes(3, 1)
            for column, label in enumerate(table.headers):
                width = max([len(label), 12] + [len(str(row[column])) for row in table.rows if row[column] is not None])
                sheet.set_column(column, column, min(width + 3, 68))
            if not table.rows:
                sheet.write_row(2, 0, table.headers, header)
                continue
            sheet.add_table(2, 0, 2 + len(table.rows), len(table.headers) - 1, {
                "style": "Table Style Medium 4",
                "columns": [{"header": label, "header_format": header} for label in table.headers],
            })
            for index, row in enumerate(table.rows, 3):
                for column, cell in enumerate(row):
                    fmt = day if isinstance(cell, date) else percent if table.headers[column] == "Изменение" else None
                    sheet.write(index, column, cell, fmt)
    return stream.getvalue()


def csv_value(value):
    if isinstance(value, str) and (value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n"))):
        return "'" + value
    return value


def render_csv(report: ExportReport) -> bytes:
    stream = StringIO(newline="")
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(("Раздел", "Запись", "Код записи", "Отдел", "Показатель", "Значение",
                     "Предыдущий период", "Изменение (%)"))
    for table in report_tables(report):
        for row in table.rows:
            if table.title == "Показатели":
                label, value, previous, change = row
                writer.writerow((table.title, None, None, None, label, value, previous,
                                 round(change * 100, 4) if change is not None else None))
            elif table.title in ("Фильтры", "Статусы обращений"):
                writer.writerow((table.title, None, None, None, row[0], csv_value(row[1]), None, None))
            else:
                key = [csv_value(value) for value in row[:table.keys]] + [None] * (3 - table.keys)
                for label, value in zip(table.headers[table.keys:], row[table.keys:]):
                    writer.writerow((table.title, *key, label, value, None, None))
    return stream.getvalue().encode("utf-8-sig")


def render_pdf(report: ExportReport) -> bytes:
    from app.core.analytics_pdf import build_pdf

    return build_pdf(report)


EXPORTERS = {
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", render_xlsx),
    "pdf": ("application/pdf", render_pdf),
    "csv": ("text/csv", render_csv),
}
