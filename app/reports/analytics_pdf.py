"""Shared weekly and monthly PDF layout for analytics dashboard data."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from html import escape
from io import BytesIO
from math import ceil, isfinite
from typing import Any, Literal
from urllib.parse import urlsplit

from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph, Table, TableStyle

from app.reports.formatting import report_number, report_position
from app.reports.insights import report_signals
from app.reports.pagespeed import pagespeed_audit

_PAGE_WIDTH, _PAGE_HEIGHT = A4
_MARGIN = 29
_WIDTH = _PAGE_WIDTH - 2 * _MARGIN
_GAP = 12
_BOTTOM = 789
_NAVY = HexColor("#0F273F")
_INK = _NAVY
_MUTED = HexColor("#404F60")
_ORANGE = HexColor("#DF521C")
_PAPER = HexColor("#FFFAF8")
_GRID = HexColor("#E5DDDA")
_STRIPE = HexColor("#F0F9FF")
_UP = HexColor("#387A23")
_METRIC_TINTS = (HexColor("#FCF7F2"), HexColor("#F2F8FF"), HexColor("#FDF2F7"))
_CHANNEL_COLORS = tuple(map(HexColor, ("#895BF1", "#FFB639", "#207FFD", "#DA58EE", "#009E8A", "#677C92")))
_BODY_TOP = 54
_FONT = "Helvetica"
_BOLD = "Helvetica-Bold"
_MISSING = "-"
_MEASURES = {
    "gsc_clicks": "Google search clicks",
    "gsc_impressions": "Search impressions",
    "gsc_ctr": "Search click-through rate",
    "gsc_position": "Average search position",
    "ga4_totalUsers": "GA4 users (all channels)",
    "ga4_sessions": "GA4 sessions (all channels)",
    "ga4_screenPageViews": "GA4 page views (all channels)",
}
_HEADERS = {
    "date": "Date", "page": "Page", "query": "Search query", "clicks": "Clicks",
    "impressions": "Impr.", "ctr_percent": "CTR", "position": "Position",
    "totalUsers": "Users", "sessions": "Sessions", "screenPageViews": "Views",
}


def _date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _range(start, end):
    if not start or not end:
        return "Reporting dates unavailable"
    if start.replace(day=1) == end.replace(day=1):
        return f"{start.day}-{end.day} {end:%B %Y}"
    return f"{start:%d %b %Y} - {end:%d %b %Y}"


def _number(value):
    return isinstance(value, (int, float)) and isfinite(value)


def _metric(key, value):
    if value is None or isinstance(value, str) and not value.strip():
        return _MISSING
    normalized = str(key).lower().replace("_", "").replace(" ", "").replace(".", "")
    if normalized in ("gscposition", "position", "avgposition", "averageposition", "averagesearchposition"):
        return report_position(value)
    if _number(value):
        if key in ("gsc_ctr", "ctr_percent"):
            return f"{value:.2f}%"
        return report_number(value)
    if key == "date" and (day := _date(value)):
        return day.strftime("%d %b")
    return str(value)


def _change(kpi):
    value = kpi.get("change")
    if not _number(value) or kpi.get("trend") == "unavailable":
        return _MISSING, _MUTED
    if not value:
        return "No change", _MUTED
    magnitude = report_number(abs(value))
    improved = kpi.get("trend") == "up"
    if kpi.get("change_unit") == "positions":
        return f"{magnitude} positions {'better' if improved else 'worse'}", _UP if improved else _NAVY
    percentage_points = kpi.get("change_unit") == "percentage_points"
    amount = f"{abs(value):.2f} pp" if percentage_points else f"{magnitude}%"
    return f"{'Up' if value > 0 else 'Down'} {amount}", _UP if improved else _NAVY


def _signal_detail(signal):
    return " ".join(filter(None, (signal["fact"], signal.get("meaning") or signal.get("context"))))


def _keyword_comparison_column(label):
    normalized = "".join(character for character in str(label).lower() if character.isalnum())
    return any(part in normalized for part in (
        "change", "delta", "previous", "prior", "lastmonth", "monthovermonth", "mom",
        "lastweek", "weekoverweek", "wow",
    ))


class _PeriodReport:
    def __init__(self, output, dashboard, period, client_name, comparison):
        self.weekly = period == "weekly"
        self.period_unit = "week" if self.weekly else "month"
        self.report_title = f"{period.title()} SEO Report"
        self.canvas = Canvas(output, pagesize=A4)
        self.canvas.setTitle(f"{client_name} {self.report_title}")
        self.canvas.setAuthor("")
        self.canvas.setCreator("")
        self.canvas.setProducer("")
        self.dashboard = dashboard
        self.client_name = client_name
        self.show_comparison = not comparison
        self.kpis = {kpi.get("key"): kpi for kpi in dashboard.get("kpis", [])}
        self.tables = dashboard.get("tables", {})
        self.site_url = dashboard.get("sources", {}).get("gsc", {}).get("site_url") or ""
        self.site = self.site_url.removeprefix("sc-domain:")
        if "://" in self.site:
            try:
                self.site = urlsplit(self.site).hostname or self.site
            except ValueError:
                pass
        dates = dashboard.get("period", {})
        self.start = _date(dates.get("start_date"))
        self.end = _date(dates.get("end_date"))
        self.previous_start = _date(dates.get("comparison_start_date"))
        self.previous_end = _date(dates.get("comparison_end_date"))
        self.period_label = (
            _range(self.start, self.end) if self.weekly else
            self.start.strftime("%B %Y") if self.start else "Reporting period"
        )
        self.current = self._comparison_label(self.start, self.end, "Current period")
        self.previous = self._comparison_label(self.previous_start, self.previous_end, "Previous period")
        self.pages = []
        self.started = False

    def _comparison_label(self, start, end, fallback):
        if self.weekly:
            return _range(start, end) if start and end else fallback
        return start.strftime("%B") if start else fallback

    def paragraph(self, value, *, size=9, bold=False, color=_INK):
        return Paragraph(escape(str(value)), ParagraphStyle(
            "ReportText", fontName=_BOLD if bold else _FONT, fontSize=size,
            leading=size * 1.23, textColor=color, splitLongWords=True,
        ))

    def text(self, value, x, top, width=_WIDTH, **style):
        item = self.paragraph(value, **style)
        _, height = item.wrap(width, _PAGE_HEIGHT)
        item.drawOn(self.canvas, x, _PAGE_HEIGHT - top - height)
        return height

    def box(self, x, top, width, height, color=white, *, radius=4, border=False):
        self.canvas.setFillColor(color)
        self.canvas.setStrokeColor(_GRID)
        self.canvas.setLineWidth(0.6)
        self.canvas.roundRect(x, _PAGE_HEIGHT - top - height, width, height, radius,
                              fill=1, stroke=int(border))

    def line(self, x1, top, x2, color=_GRID):
        self.canvas.setStrokeColor(color)
        self.canvas.setLineWidth(0.65)
        self.canvas.line(x1, _PAGE_HEIGHT - top, x2, _PAGE_HEIGHT - top)

    def page(self):
        if self.started:
            self.pages.append(dict(self.canvas.__dict__))
            self.canvas._startPage()
        self.started = True
        self.canvas.setFillColor(_PAPER)
        self.canvas.rect(0, 0, _PAGE_WIDTH, _PAGE_HEIGHT, fill=1, stroke=0)
        label = (self.site or self.client_name).upper()[:120]
        while stringWidth(label, _BOLD, 9) > _WIDTH:
            label = label[:-5].rstrip() + "..."
        self.text(label, _MARGIN, 19, size=9, bold=True)
        self.line(_MARGIN, 36, _PAGE_WIDTH - _MARGIN)
        return _BODY_TOP

    def fit(self, top, height):
        return self.page() if top + height > _BOTTOM else top

    def section(self, title, top, first_block_height):
        heading = self.paragraph(title, size=17, bold=True)
        _, height = heading.wrap(_WIDTH - 10, _PAGE_HEIGHT)
        top = self.fit(top, height + 8 + first_block_height)
        self.line(_MARGIN, top + 10, _MARGIN + 6, _ORANGE)
        heading.drawOn(self.canvas, _MARGIN + 10, _PAGE_HEIGHT - top - height)
        return top + height + 8

    def finish(self):
        self.pages.append(dict(self.canvas.__dict__))
        for number, state in enumerate(self.pages, 1):
            self.canvas.__dict__.update(state)
            self.line(_MARGIN, 798, _PAGE_WIDTH - _MARGIN, _MUTED)
            self.text(f"{self.report_title.upper()} / {self.period_label.upper()}", _MARGIN, 808,
                      size=9, bold=True)
            self.canvas.setFillColor(_NAVY)
            self.canvas.setFont(_BOLD, 9)
            self.canvas.drawRightString(_PAGE_WIDTH - _MARGIN, _PAGE_HEIGHT - 816,
                                        f"{number:02d} / {len(self.pages):02d}")
            self.canvas.showPage()
        self.canvas.save()

    def note_parts(self, title, detail, width, text_color):
        heading = self.paragraph(title, size=9.5, bold=True, color=text_color or _INK)
        body = self.paragraph(detail, size=9, color=text_color or _MUTED)
        heading.wrap(width - 24, _PAGE_HEIGHT)
        body.wrap(width - 24, _PAGE_HEIGHT)
        return heading, body

    def note(self, title, detail, x, top, width=_WIDTH, minimum=42, color=white, *, text_color=None, accent=None):
        heading, body = self.note_parts(title, detail, width, text_color)
        height = max(minimum, 25 + heading.height + body.height)
        top = self.fit(top, height)
        self.box(x, top, width, height, color, radius=2)
        if accent:
            self.box(x, top, 2, height, accent, radius=1)
        heading.drawOn(self.canvas, x + 12, _PAGE_HEIGHT - top - 10 - heading.height)
        body.drawOn(self.canvas, x + 12, _PAGE_HEIGHT - top - 14 - heading.height - body.height)
        return top + height

    def series(self, source, metric):
        chart = self.dashboard.get("charts", {}).get(source, {})
        values = next((series.get("data", []) for series in chart.get("datasets", [])
                       if series.get("label") == metric), [])
        return list(zip(chart.get("labels", []), values))

    def chart(self, title, series, x, top, width, height, *, color=_NAVY, reference=None):
        self.text(title, x + 12, top + 10, width - 24, size=11, bold=True)
        right = x + width - 18
        upper, lower = top + 33, top + height - (38 if reference is not None else 22)
        values = [value for _, value in series if _number(value)]
        steps = 4 if height >= 170 else 2
        peak = max(values + ([reference] if reference is not None else []))
        tick = max(1, ceil(peak / steps))
        maximum = tick * steps
        left = x + max(30, 14 + stringWidth(report_number(maximum), _FONT, 7))
        for i in range(steps + 1):
            level = lower - (lower - upper) * i / steps
            self.line(left, level, right)
            self.canvas.setFillColor(_MUTED)
            self.canvas.setFont(_FONT, 7)
            self.canvas.drawRightString(left - 4, _PAGE_HEIGHT - level - 2, report_number(i * tick))
        if reference is not None:
            level = lower - reference / maximum * (lower - upper)
            self.canvas.saveState()
            self.canvas.setDash(3, 2)
            self.line(left, level, right, _MUTED)
            self.canvas.restoreState()
            self.text(f"Dashed: previous period average, {reference:.1f} per day",
                      x + 12, top + height - 16, width - 24, size=7.5, color=_MUTED)
        for i, (label, value) in enumerate(series):
            fraction = (i + 0.5) / len(series)
            px = left + (right - left) * fraction
            if len(series) <= 7 or i in (0, len(series) - 1):
                day = _date(label)
                self.canvas.setFillColor(_MUTED)
                self.canvas.setFont(_FONT, 7)
                self.canvas.drawCentredString(px, _PAGE_HEIGHT - lower - 12,
                                              f"{day.day} {day:%b}" if day else str(label))
            if _number(value) and value > 0:
                w = min(30, (right - left) / len(series) * 0.66)
                self.canvas.setFillColor(color)
                self.canvas.rect(px - w / 2, _PAGE_HEIGHT - lower, w,
                                 (lower - upper) * value / maximum, stroke=0, fill=1)

    def charts(self, top, charts, *, height=126):
        if not charts:
            return top
        top = self.fit(top, 105)
        height = min(height, _BOTTOM - top)
        self.box(_MARGIN, top, _WIDTH, height, border=True)
        width = (_WIDTH - _GAP * (len(charts) - 1)) / len(charts)
        for index, (title, series, color, reference) in enumerate(charts):
            self.chart(title, series, _MARGIN + index * (width + _GAP), top, width, height,
                       color=color, reference=reference)
        return top + height + _GAP

    def table(self, labels, rows, width, *, weights=None, compact=False):
        header = [self.paragraph(value, size=8, bold=True, color=white) for value in labels]
        size = 7.8 if compact else 8.7
        body = [[value if isinstance(value, Paragraph) else self.paragraph(value, size=size, bold=i == 0)
                 for i, value in enumerate(row)]
                for row in rows]
        weights = weights or [1] * len(labels)
        padding = 2.7 if compact else 7.1
        table = Table([header, *body], colWidths=[width * w / sum(weights) for w in weights],
                      repeatRows=1, splitInRow=1, cornerRadii=[4, 4, 0, 0])
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), _NAVY),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [white, _STRIPE]),
            ("LINEBELOW", (0, -1), (-1, -1), 0.4, _GRID),
            ("TOPPADDING", (0, 0), (-1, -1), padding),
            ("BOTTOMPADDING", (0, 0), (-1, -1), padding),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        return table

    def keyword_data(self):
        data = self.tables.get("google_sheets", {})
        columns = [column for column in data.get("columns", [])
                   if self.show_comparison or not _keyword_comparison_column(column)]
        rows = [row for row in data.get("rows", [])
                if any(row.get(column) is not None and str(row[column]).strip() for column in columns)]
        return columns, rows

    def data_table(self, key, width, *, compact=False):
        data = self.tables.get(key, {})
        columns = data.get("columns", [])
        rows = data.get("rows", [])
        if not columns or not rows:
            return None
        labels = [_HEADERS.get(c, c) for c in columns]
        weights = [max(2, len(columns) - 2)] + [1] * (len(columns) - 1) if key in ("top_pages", "top_queries") else None
        values = [[_metric(c, row.get(c)) for c in columns] for row in rows]
        values = [row for row in values if any(value != _MISSING for column, value in zip(columns, row) if column != "date")]
        if not values:
            return None
        return self.table(labels, values, width, weights=weights, compact=compact)

    def draw_table(self, table, x, top, width):
        _, height = table.wrap(width, _BOTTOM - top)
        table.drawOn(self.canvas, x, _PAGE_HEIGHT - top - height)
        return top + height

    def table_section(self, title, table, top, description=None, *, link=None, section_title=None):
        detail_width = _WIDTH - (stringWidth(link[0], _BOLD, 9) + 2 + _GAP if link else 0)
        description_height = self.paragraph(description).wrap(detail_width, _PAGE_HEIGHT)[1] if description else 0
        heading_height = self.paragraph(title, size=13, bold=True).wrap(_WIDTH, _PAGE_HEIGHT)[1]
        section_height = 0
        if section_title:
            section_height = self.paragraph(section_title, size=17, bold=True).wrap(_WIDTH - 10, _PAGE_HEIGHT)[1] + 8
        # A section should start with a complete data row. In-row splitting is
        # still available on a fresh page for cells taller than the body area.
        table.splitInRow = 0
        starts_here = table.split(_WIDTH, _BOTTOM - top - section_height - heading_height - description_height - 8)
        table.splitInRow = 1
        if not starts_here and top != _BODY_TOP:
            top = self.page()
        if section_title:
            top = self.section(section_title, top, 0)
        top += self.text(title, _MARGIN, top, size=13, bold=True) + 4
        if description:
            width = _WIDTH
            if link:
                label, url = link
                label_width = stringWidth(label, _BOLD, 9) + 2
                label_x = _MARGIN + _WIDTH - label_width
                linked_label = Paragraph(f'<link href="{escape(url, quote=True)}"><u>{escape(label)}</u></link>',
                                         ParagraphStyle("KeywordLink", fontName=_BOLD, fontSize=9,
                                                        leading=11.07, textColor=_NAVY))
                linked_label.wrap(label_width, _PAGE_HEIGHT)
                linked_label.drawOn(self.canvas, label_x, _PAGE_HEIGHT - top - linked_label.height)
                width -= label_width + _GAP
            top += self.text(description, _MARGIN, top, width, size=9, color=_MUTED)
        return self.flow_table(table, top + 4)

    def flow_table(self, table, top):
        while table.wrap(_WIDTH, _BOTTOM - top)[1] > _BOTTOM - top:
            parts = table.split(_WIDTH, _BOTTOM - top)
            if parts:
                self.draw_table(parts[0], _MARGIN, top, _WIDTH)
                table = parts[1]
            elif top == _BODY_TOP:
                raise ValueError("Report table cannot fit on a page.")
            top = self.page()
        return self.draw_table(table, _MARGIN, top, _WIDTH) + _GAP

    def cover(self, improvements, declines, plans, audits):
        self.page()
        inset = _MARGIN + 25
        content_width = _WIDTH - 50
        self.box(_MARGIN, 55, _WIDTH, 126, _NAVY, radius=10)
        self.box(_MARGIN + 16, 79, 2.5, 29, _ORANGE, radius=1)
        self.text(self.report_title, inset, 75, content_width, size=31, bold=True, color=white)
        self.text("Performance overview and key insights for your website.", inset, 115,
                  content_width, size=9.5, color=white)
        website = self.site or self.client_name
        if self.site and self.client_name.casefold() != self.site.casefold():
            website = f"{self.client_name} / {self.site}"
        website = f"Website: {website[:125]}" + ("..." if len(website) > 125 else "")
        website_width = content_width * 0.46
        website_label = self.paragraph(website, size=9, color=white)
        _, website_height = website_label.wrap(website_width, _PAGE_HEIGHT)
        while website_height > 3 * website_label.style.leading:
            website = website[:-5].rstrip() + "..."
            website_label = self.paragraph(website, size=9, color=white)
            _, website_height = website_label.wrap(website_width, _PAGE_HEIGHT)
        website_label.drawOn(self.canvas, inset, _PAGE_HEIGHT - 140 - website_height)
        dates_x = inset + content_width * 0.48
        self.text(f"Reporting period: {_range(self.start, self.end)}", dates_x, 140,
                  content_width * 0.52, size=9, color=white)
        if self.show_comparison and self.previous_start and self.previous_end:
            self.text(f"Compared with {_range(self.previous_start, self.previous_end)}", dates_x, 155,
                      content_width * 0.52, size=8, color=white)

        top = 181 + _GAP
        featured = [(key, tint) for key, tint in zip(("gsc_impressions", "gsc_clicks", "gsc_ctr"), _METRIC_TINTS)
                    if _metric(key, self.kpis.get(key, {}).get("value")) != _MISSING]
        if featured:
            top += self.text("Key Metrics Overview", _MARGIN, top, size=14, bold=True) + 6
        for i, (key, tint) in enumerate(featured):
            width = (_WIDTH - _GAP * (len(featured) - 1)) / len(featured)
            x = _MARGIN + i * (width + _GAP)
            kpi = self.kpis.get(key, {})
            self.box(x, top, width, 58, tint, border=True)
            self.text(_MEASURES[key], x + 11, top + 8, width - 22, size=8.5)
            value = _metric(key, kpi.get("value"))
            label, color = _change(kpi)
            label_width = (stringWidth(label, _FONT, 7.6) + 7
                           if self.show_comparison and label != _MISSING else 0)
            value_width = width - 22 - label_width
            size = 22 * min(1, value_width / max(stringWidth(value, _BOLD, 22), 1))
            self.text(value, x + 11, top + 25, value_width, size=size, bold=True)
            if label_width:
                self.text(label, x + width - label_width - 9, top + 34, label_width, size=7.6, color=color)
        if featured:
            top += 58 + _GAP

        summary = self.period_summary(plans if self.weekly else (), audits)
        if improvements or declines:
            summary += (("Period changes", f"{len(improvements)} metrics improved and {len(declines)} declined."),)
        if not summary:
            if not self.weekly:
                top = self.planning(plans, top)
            return 0, top
        label_width = 118
        detail_x = _MARGIN + label_width + 15
        detail_width = _WIDTH - label_width - 23
        summary_rows = [(title, self.paragraph(detail if len(detail) <= 200 else detail[:197] + "...", size=8.8))
                        for title, detail in summary]
        row_heights = [max(22, detail.wrap(detail_width, _PAGE_HEIGHT)[1] + 8) for _, detail in summary_rows]
        self.box(_MARGIN, top, _WIDTH, 33 + sum(height + 4 for height in row_heights))
        self.text(f"Whole {self.period_unit} in 30 seconds", _MARGIN + 6, top + 7, size=14, bold=True)
        top += 29
        for (title, detail), height in zip(summary_rows, row_heights):
            self.box(_MARGIN + 6, top, label_width, 22, _NAVY, radius=1)
            title_width = stringWidth(title, _BOLD, 8.5)
            self.text(title, _MARGIN + 6 + (label_width - title_width) / 2, top + 5, label_width,
                      size=8.5, bold=True, color=white)
            detail.drawOn(self.canvas, detail_x, _PAGE_HEIGHT - top - 4 - detail.height)
            top += height + 4
        top += _GAP
        if not self.weekly:
            top = self.planning(plans, top)

        featured_signals = []
        for signal in improvements[:3]:
            detail = Paragraph(f"<b>{escape(signal['title'])}</b> — {escape(_signal_detail(signal))}",
                               self.paragraph("", size=8.8).style)
            _, height = detail.wrap(_WIDTH - 28, _PAGE_HEIGHT)
            if top + 42 + sum(item.height + 10 for item in featured_signals) + height > _BOTTOM:
                break
            featured_signals.append(detail)
        if not featured_signals:
            return 0, top
        self.box(_MARGIN, top, _WIDTH, 28, _NAVY, radius=1)
        self.text("Positive signals", _MARGIN + 10, top + 6, size=13, bold=True, color=white)
        top += 39
        for detail in featured_signals:
            self.canvas.setFillColor(_NAVY)
            self.canvas.circle(_MARGIN + 12, _PAGE_HEIGHT - top - 5, 1.8, fill=1, stroke=0)
            detail.drawOn(self.canvas, _MARGIN + 22, _PAGE_HEIGHT - top - detail.height)
            top += detail.height + 10
        return len(featured_signals), top

    def period_summary(self, plans, audits):
        def totals(fields):
            values = [(title, _metric(key, self.kpis.get(key, {}).get("value"))) for key, title in fields]
            return ", ".join(f"{title}: {value}" for title, value in values if value != _MISSING)

        search = totals((("gsc_clicks", "Clicks"), ("gsc_impressions", "Impressions"),
                         ("gsc_ctr", "CTR"), ("gsc_position", "Average position")))
        audience = totals((("ga4_totalUsers", "Users"), ("ga4_sessions", "Sessions"),
                           ("ga4_screenPageViews", "Page views")))
        channels = {name: count for name, count in (self.dashboard.get("visitor_channels") or {}).items()
                    if _number(count) and count > 0}
        if channels:
            channel = max(channels, key=channels.get)
            leader = f"Top acquisition channel: {channel} ({report_number(channels[channel])} users)"
            audience = f"{audience} / {leader}" if audience else leader

        pages = len(self.tables.get("top_pages", {}).get("rows", []))
        queries = len(self.tables.get("top_queries", {}).get("rows", []))
        keyword_columns, keyword_rows = self.keyword_data()
        rankings = []
        if pages:
            rankings.append(f"Top pages: {pages}.")
        if queries:
            rankings.append(f"Search queries: {queries}.")
        if keyword_rows:
            rankings.append(f"{len(keyword_rows)} tracked keyword rows available.")
            first = {name.casefold().strip(): keyword_rows[0].get(name) for name in keyword_columns}
            keyword = first.get("keyword") or first.get("target keyword")
            position = first.get("position") or first.get("current position") or first.get("rank")
            if keyword and position:
                rankings.append(f"Tracked example: {keyword} at position {_metric('position', position)}.")
        speed = [f"{strategy.title()}: {score}" for strategy, (audit, _) in audits.items()
                 if audit and (score := dict(audit[2]).get("Performance score")) is not None]
        summary = [(title, detail) for title, detail in
                   (("Search performance", search), ("Audience and traffic", audience)) if detail]
        if rankings:
            summary.append(("Rankings and keywords", " ".join(rankings)))
        if speed:
            summary.append(("PageSpeed scores", " / ".join(speed)))
        if plans:
            activity = "activity" if len(plans) == 1 else "activities"
            summary.append((f"Next {self.period_unit}", f"{len(plans)} planned {activity}. First: {plans[0]}"))
        return tuple(summary)

    def performance(self, signals, top):
        metrics = [(key, label, self.kpis.get(key, {})) for key, label in _MEASURES.items()]
        compare = self.show_comparison and any(_metric(key, kpi.get("previous_value")) != _MISSING
                                               for key, _, kpi in metrics)
        labels = ["Measure", self.current]
        if compare:
            labels.extend([self.previous, "Change"])
        rows = []
        for key, label, kpi in metrics:
            current = _metric(key, kpi.get("value"))
            previous = _metric(key, kpi.get("previous_value"))
            if current == _MISSING and (not compare or previous == _MISSING):
                continue
            row = [label, current]
            if compare:
                change, color = _change(kpi)
                row.extend([previous, self.paragraph(change, size=8.7, bold=True, color=color)])
            rows.append(row)

        clicks = self.series("gsc_daily", "clicks")
        clicks_title = "Daily search clicks"
        if not self.weekly and self.start and self.end:
            weeks = {}
            for label, value in clicks:
                day = _date(label)
                if day and self.start <= day <= self.end and _number(value):
                    group = (day - self.start).days // 7
                    weeks[group] = weeks.get(group, 0) + value
            if 0 < len(weeks) <= 7:
                days = (self.end - self.start).days + 1
                clicks_title = "Clicks by reporting week"
                clicks = [(f"{7 * i + 1}-{min(7 * i + 7, days)}", value) for i, value in sorted(weeks.items())]
        impressions = self.series("gsc_daily", "impressions")
        previous = self.kpis.get("gsc_impressions", {}).get("previous_value")
        reference = None
        if self.show_comparison and _number(previous) and self.previous_start and self.previous_end:
            reference = previous / max(1, (self.previous_end - self.previous_start).days + 1)
        charts = []
        if any(_number(value) for _, value in clicks):
            charts.append((clicks_title, clicks, _NAVY, None))
        if any(_number(value) for _, value in impressions):
            charts.append(("Daily search impressions", impressions, _ORANGE, reference))
        if not rows and not charts:
            return top

        title = "Weekly performance" if self.weekly else f"{self.current} vs. {self.previous}" if compare else self.current
        if rows:
            table = self.table(labels, rows, _WIDTH, weights=[2.2, 1, 1, 1.4][:len(labels)], compact=True)
            table_height = table.wrap(_WIDTH, _PAGE_HEIGHT)[1]
            top = self.section(title, top, min(table_height, 50))
            top = self.flow_table(table, top)
        else:
            top = self.section(title, top, 126)
        top = self.charts(top, charts)
        if not compare:
            return top
        insight_titles = {signal["title"] for signal in signals}
        for i, (key, context) in enumerate((
            ("gsc_ctr", "This shows the share of Google Search impressions that turned into clicks."),
            ("gsc_position", "A lower number means the site's top result appeared closer to the top of Google Search."),
        )):
            kpi = self.kpis.get(key, {})
            current = _metric(key, kpi.get("value"))
            previous = _metric(key, kpi.get("previous_value"))
            metric = _MEASURES[key]
            if current == _MISSING or metric in insight_titles:
                continue
            detail = (f"{current} this period, compared with {previous} last period. {context}"
                      if previous != _MISSING else f"{current} this period. {context}")
            top = self.note(metric, detail, _MARGIN, top, color=_PAPER, accent=(_NAVY, _ORANGE)[i]) + _GAP
        return top

    def audience(self, top):
        channels = sorted(((name, value) for name, value in (self.dashboard.get("visitor_channels") or {}).items()
                           if _number(value) and value > 0), key=lambda pair: (-pair[1], pair[0]))
        if len(channels) > 6:
            channels = channels[:5] + [("Remaining channels", sum(value for _, value in channels[5:]))]
        charts = []
        for metric, title, color in (("totalUsers", "Daily GA4 users", _NAVY),
                                     ("screenPageViews", "Daily GA4 page views", _ORANGE)):
            series = self.series("ga4_daily", metric)
            if any(_number(value) for _, value in series):
                charts.append((title, series, color, None))
        if not channels and not charts:
            return top
        channel_height = max(122, 24 + 17 * len(channels))
        top = self.section("Traffic and engagement", top, channel_height + 20 if channels else 126)
        if channels:
            channel_top = top + self.text("GA4 first-user acquisition channel", _MARGIN, top, size=9, color=_MUTED) + 5
            self.box(_MARGIN, channel_top, _WIDTH, channel_height, border=True)
            total = sum(value for _, value in channels)
            start = 90
            cx, cy = _MARGIN + 75, _PAGE_HEIGHT - channel_top - channel_height / 2
            for i, (name, value) in enumerate(channels):
                arc = -360 * value / total
                self.canvas.setFillColor(_CHANNEL_COLORS[i])
                self.canvas.wedge(cx - 49, cy - 49, cx + 49, cy + 49, start, arc, stroke=0, fill=1)
                start += arc
                y = channel_top + 13 + 17 * i
                self.box(184, y + 3, 7, 7, _CHANNEL_COLORS[i], radius=1)
                self.text(name, 198, y, 170, size=9, bold=True)
                self.canvas.setFillColor(_MUTED)
                self.canvas.setFont(_FONT, 9)
                self.canvas.drawRightString(_PAGE_WIDTH - 45, _PAGE_HEIGHT - y - 9,
                                            f"{report_number(value)} users / {100 * value / total:.1f}%")
                self.line(198, y + 13, _PAGE_WIDTH - 45)
            self.canvas.setFillColor(white)
            self.canvas.circle(cx, cy, 35, fill=1, stroke=0)
            self.canvas.setFillColor(_NAVY)
            count = report_number(total)
            size = min(22, 65 * 22 / max(1, stringWidth(count, _BOLD, 22)))
            self.canvas.setFont(_BOLD, size)
            self.canvas.drawCentredString(cx, cy, count)
            self.canvas.setFont(_FONT, 8)
            self.canvas.drawCentredString(cx, cy - 13, "GA4 users")
            top = channel_top + channel_height + _GAP
        return self.charts(top, charts)

    def rankings(self, top):
        page_table = self.data_table("top_pages", _WIDTH)
        query_table = self.data_table("top_queries", _WIDTH)
        keyword_columns, keyword_rows = self.keyword_data()
        if page_table is None and query_table is None and not keyword_rows:
            return top
        count = len(keyword_rows)
        spreadsheet_id = self.dashboard.get("sources", {}).get("google_sheets", {}).get("spreadsheet_id")
        link = None
        limit = 20
        if count > 10 and isinstance(spreadsheet_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
            link = ("View all keywords", f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit")
            limit = 10
        keyword_table = None
        if keyword_rows:
            values = [[_metric(column, row.get(column)) for column in keyword_columns] for row in keyword_rows[:limit]]
            keyword_table = self.table(keyword_columns, values, _WIDTH)
        title = "Rankings and top pages"
        if page_table is not None:
            top = self.table_section("Top performing pages", page_table, top, "Selected pages, ordered by clicks.",
                                     section_title=title)
        pages = self.tables.get("top_pages", {}).get("rows", [])
        visible_pages = [row for row in pages if _number(row.get("impressions"))]
        if self.show_comparison and page_table is not None and visible_pages:
            best = max(visible_pages, key=lambda row: row["impressions"])
            page = str(best.get("page") or "The highest-visibility page")
            if len(page) > 225:
                page = page[:222] + "..."
            detail = f"{page} recorded {_metric('impressions', best['impressions'])} impressions"
            if _number(best.get("clicks")):
                detail += f" and {_metric('clicks', best['clicks'])} clicks"
            detail += " among the pages shown."
            top = self.note("Highest-visibility page to review", detail, _MARGIN, top, color=_NAVY,
                            text_color=white, accent=_ORANGE) + 15
        if query_table is not None:
            top = self.table_section("What people searched", query_table, top,
                                     "Selected Search Console queries from the stored report.",
                                     section_title=title if page_table is None else None)
        if keyword_table is None:
            return top
        description = "Current keyword snapshot from the linked sheet."
        if count > limit:
            description = f"Showing the first {limit} rows from the linked sheet."
        return self.table_section("Targeted Keyword Positioning", keyword_table, top, description, link=link,
                                  section_title=title if page_table is None and query_table is None else None)

    def page_speed_audits(self, google_cloud_console_key):
        strategies = ("mobile", "desktop")
        with ThreadPoolExecutor(max_workers=2) as pool:
            audits = {strategy: pool.submit(pagespeed_audit, self.site_url, strategy=strategy, api_key=google_cloud_console_key)
                      for strategy in strategies}
        return {strategy: audit.result() for strategy, audit in audits.items()}

    def page_speed(self, results, top):
        audits = [(strategy.title(), audit) for strategy, (audit, _) in results.items() if audit is not None]
        if not audits:
            return top
        width = (_WIDTH - _GAP * (len(audits) - 1)) / len(audits)
        heights = []
        for _, (url, _, metrics) in audits:
            url_height = self.paragraph(url, size=7.5).wrap(width - 24, _PAGE_HEIGHT)[1] if url else 0
            heights.append(47 + 21 * len(metrics) + url_height + (9 if url else 0))
        top = self.section("PageSpeed Insights", top, max(heights))
        for index, ((title, audit), height) in enumerate(zip(audits, heights)):
            x = _MARGIN + index * (width + _GAP)
            self.pagespeed_card(x, top, width, height, title, audit)
        return top + max(heights) + _GAP

    def pagespeed_card(self, x, top, width, height, title, audit):
        self.box(x, top, width, height, _PAPER, border=True)
        self.text(title, x + 12, top + 9, width - 24, size=14, bold=True)
        tested_url, timestamp, metrics = audit
        audited_on = _date(timestamp.partition("T")[0])
        label = f"{audited_on:%d %B %Y} / Lab measurements" if audited_on else "Lab measurements"
        self.text(label, x + 12, top + 27, width - 24, size=8.5, color=_MUTED)
        for i, (name, value) in enumerate(metrics):
            row_top = top + 41 + 21 * i
            self.box(x + 9, row_top, width - 18, 21, _NAVY if i % 2 else white, radius=0)
            color = white if i % 2 else _NAVY
            self.text(name, x + 12, row_top + 5, width - 82, size=8.5, color=color)
            self.canvas.setFont(_BOLD, 9)
            self.canvas.setFillColor(color)
            self.canvas.drawRightString(x + width - 12, _PAGE_HEIGHT - row_top - 13, value)
        if tested_url:
            self.text(tested_url, x + 12, top + 47 + 21 * len(metrics), width - 24, size=7.5, color=_MUTED)

    def planning(self, plans, top):
        if not plans:
            return top
        title = f"Next {self.period_unit.title()} Plan"
        top = self.section(title, top, 47)
        width = _WIDTH - 51
        for plan in plans:
            part = self.paragraph(plan, size=9.8, bold=True, color=white)
            first = True
            while part is not None:
                top = self.fit(top, 35)
                _, text_height = part.wrap(width, _PAGE_HEIGHT)
                remainder = None
                if text_height + 20 > _BOTTOM - top:
                    pieces = part.split(width, _BOTTOM - top - 20)
                    if not pieces:
                        top = self.page()
                        continue
                    part, remainder = pieces
                    _, text_height = part.wrap(width, _PAGE_HEIGHT)
                height = max(35, text_height + 20)
                self.box(_MARGIN, top, _WIDTH, height, _NAVY, radius=2)
                self.box(_MARGIN, top, 2, height, _ORANGE, radius=1)
                if first:
                    self.canvas.setStrokeColor(white)
                    self.canvas.roundRect(_MARGIN + 12, _PAGE_HEIGHT - top - 22, 10, 10, 2, fill=0, stroke=1)
                part.drawOn(self.canvas, _MARGIN + 32, _PAGE_HEIGHT - top - 10 - text_height)
                top += height + 7
                part = remainder
                first = False
        return top + 5

    def appendix(self, top):
        sources = (("Google Search Console", "gsc_daily"), ("Google Analytics 4", "ga4_daily"))
        sessions = self.series("ga4_daily", "sessions")
        has_sessions = any(_number(value) for _, value in sessions)
        title = "Daily source data"
        width = (_WIDTH - _GAP) / 2
        paired = [self.data_table(key, width, compact=True) for _, key in sources]
        if all(table is not None for table in paired):
            heights = [table.wrap(width, _PAGE_HEIGHT)[1] for table in paired]
            pair_height = max(heights)
            chart_space = 105 + _GAP if has_sessions else 0
            space = _BOTTOM - top
            page_space = _BOTTOM - _BODY_TOP
            # Keep both sources together when stacking them would push the
            # appendix onto an additional page.
            start_paired_page = (51 + pair_height + chart_space <= page_space
                                 and 77 + sum(heights) + chart_space > space + page_space)
            groups = []
            if 51 + pair_height <= space:
                groups = [paired]
            elif 51 + pair_height <= page_space:
                for table in paired:
                    table.splitInRow = 0
                parts = [table.split(width, space - 51) for table in paired]
                if all(len(part) == 2 for part in parts):
                    groups = list(zip(*parts))
                elif start_paired_page:
                    groups = [paired]
            if groups:
                for index, tables in enumerate(groups):
                    height = max(table.wrap(width, _PAGE_HEIGHT)[1] for table in tables)
                    top = self.page() if index else self.section(title, top, height + 22)
                    for offset, ((source, _), table) in enumerate(zip(sources, tables)):
                        x = _MARGIN + offset * (width + _GAP)
                        self.text(source, x, top, width, size=12, bold=True)
                        self.draw_table(table, x, top + 22, width)
                    top += 22 + height + _GAP
                if has_sessions:
                    self.charts(top, [("Daily GA4 sessions", sessions, _ORANGE, None)])
                return
        heading = title
        for source, key in sources:
            table = self.data_table(key, _WIDTH, compact=True)
            if table is not None:
                top = self.table_section(source, table, top, section_title=heading)
                heading = None
        if has_sessions:
            if heading:
                top = self.section(heading, top, 126)
            self.charts(top, [("Daily GA4 sessions", sessions, _ORANGE, None)])

    def change_insights(self, improvements, declines, top):
        if not improvements and not declines:
            return top
        first_group = True
        for heading, signals, color in (("Improvement opportunities", declines, white),
                                        ("Positive signals", improvements, _NAVY)):
            if not signals:
                continue
            first = signals[0]
            title, body = self.note_parts(first["title"], _signal_detail(first), _WIDTH, None)
            height = 21 + max(42, 25 + title.height + body.height)
            if first_group:
                top = self.section("Performance insights", top, height)
                first_group = False
            else:
                top = self.fit(top, height)
            top += self.text(heading, _MARGIN, top, size=13, bold=True) + 5
            for signal in signals:
                top = self.note(signal["title"], _signal_detail(signal), _MARGIN, top,
                                color=color, text_color=white if color == _NAVY else None,
                                accent=_ORANGE if color == _NAVY else _NAVY) + 8
        return top + 4


def generate_analytics_pdf(
    dashboard: dict[str, Any],
    period: Literal["monthly", "weekly"],
    client_name: str,
    *,
    comparison: bool = False,
    next_plans: list[str] | None = None,
    openai_api_key: str | None = None,
    google_cloud_console_key: str | None = None,
) -> bytes:
    output = BytesIO()
    report = _PeriodReport(output, dashboard, period, client_name, comparison)
    plans = [plan.strip() for plan in next_plans or () if plan.strip()]
    signals = (
        report_signals(dashboard.get("kpis", []), False, openai_api_key, include_declines=True)
        if report.show_comparison else []
    )
    improvements = [signal for signal in signals if signal["direction"] == "up"]
    declines = [signal for signal in signals if signal["direction"] == "down"]
    audits = report.page_speed_audits(google_cloud_console_key)
    shown, top = report.cover(improvements, declines, plans, audits)
    top = report.performance(signals, top)
    top = report.change_insights(improvements[shown:], declines, top)
    top = report.audience(top)
    top = report.rankings(top)
    top = report.page_speed(audits, top)
    if report.weekly:
        top = report.planning(plans, top)
    report.appendix(top)
    report.finish()
    return output.getvalue()
