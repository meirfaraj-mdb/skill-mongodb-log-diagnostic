"""PDF of the project status page: figures of the day, status table, P0 and resource evolution, then the P0 details.

Drawn with the theme, fonts and page frame of the ``report-pdf`` skill. The status signs are drawn, not typed: no
usual text font has coloured signs. Data and texts come from :mod:`agent.project_summary`; nothing is read here.
"""
from __future__ import annotations

import io
from datetime import date

RED, ORANGE, GREEN, GREY = "#C62828", "#E8750A", "#1E8E3E", "#889397"
SIGNS = {"Critical": RED, "Warning": ORANGE, "OK": GREEN, "Unknown": GREY}
SOFT = {"Critical": "#E39A9A", "Warning": "#F3BC8B", "OK": "#A9D3B6"}  # the days before
HEAT = ((5, "#8E1616", "#FFFFFF"), (3, "#D14343", "#FFFFFF"), (2, "#F4B4B4", "#001E2B"), (1, "#FBDEDE", "#001E2B"),
        (0, "#E6F4EA", "#1E6B34"))  # P0 of a cluster in one day: at least, background, text


def day_label(day: str, sep: str = " ") -> str:
    d = date.fromisoformat(day)
    return f"{d:%a}{sep}{d.day} {d:%b}"


def build(path, *, rows: list[dict], day: str, project: str, links: dict, trend: dict | None, usage: dict | None,
          details: dict, notes: list[str], source_name: str) -> int:
    """Write the PDF; returns the number of pages. ``rows`` are sorted, ``links``: cluster -> relative link."""
    from . import report_pdf_export
    from .project_summary import LEVELS, RESOURCES, TITLES, global_status, limit_label, peak_label, resource_change, usage_labels
    skill = report_pdf_export._skill()
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import CondPageBreak, Flowable, KeepTogether, Paragraph, Spacer, Table, TableStyle
    font, tone = skill.fonts(), colors.HexColor
    inline = skill.Inline(lambda href: href)
    dark, muted, rule = tone(skill.BRAND_DARK), tone(skill.GREY), tone("#DDE3E2")

    def style(name, size, bold=False, color=dark, **kw):
        return ParagraphStyle(name, splitLongWords=1, fontName=font["bold" if bold else "regular"], fontSize=size,
                              leading=kw.pop("leading", size * 1.3), textColor=color, **kw)
    body, small, head = style("body", 8.5), style("small", 7.5, color=muted), style("head", 8, True, colors.white)
    strong, center = style("strong", 8.5, True), style("center", 9, True, alignment=1)
    title = style("title", 12, True, spaceBefore=8, spaceAfter=2)

    def draw_sign(c, status, x, y, size):
        """Round bullet, or a warning triangle for Critical, in the ``size`` square whose lower left is (x, y)."""
        c.saveState()
        c.setFillColor(tone(SIGNS[status]))
        c.setStrokeColor(tone(SIGNS[status]))
        if status == "Critical":
            p = c.beginPath()
            p.moveTo(x + size * .5, y + size * .93)
            p.lineTo(x + size * .98, y + size * .08)
            p.lineTo(x + size * .02, y + size * .08)
            p.close()
            c.setLineJoin(1)
            c.setLineWidth(size * .1)
            c.drawPath(p, stroke=1, fill=1)
            c.setFillColor(colors.white)
            c.rect(x + size * .45, y + size * .34, size * .1, size * .32, stroke=0, fill=1)
            c.circle(x + size * .5, y + size * .21, size * .06, stroke=0, fill=1)
        elif status == "Unknown":
            c.setLineWidth(size * .12)
            c.circle(x + size * .5, y + size * .5, size * .34, stroke=1, fill=0)
        else:
            c.circle(x + size * .5, y + size * .5, size * .42, stroke=0, fill=1)
        c.restoreState()

    class Signed(Flowable):
        """A sign, then a paragraph."""
        def __init__(self, status, text, st=body, size=9):
            super().__init__()
            self.status, self.size, self.p, self.lead = status, size, Paragraph(text, st), st.leading

        def wrap(self, width, height):
            self.h = self.p.wrap(width - self.size - 5, height)[1]
            return width, max(self.h, self.size)

        def draw(self):
            draw_sign(self.canv, self.status, 0, self.h - self.lead / 2 - self.size / 2 - .5, self.size)
            self.p.drawOn(self.canv, self.size + 5, 0)

    class Cards(Flowable):
        """Global, hardware and workload status with the clusters in each state, then the findings of the day."""
        H = 58

        def wrap(self, width, height):
            self.width = width
            return width, self.H

        def draw(self):
            c, gap = self.canv, 8
            w = (self.width - 3 * gap) / 4
            for i, (label, key) in enumerate((("GLOBAL STATUS", "status"), ("HARDWARE", "hardware"), ("WORKLOAD", "workload"),
                                              ("FINDINGS", None))):
                x = i * (w + gap)
                c.setFillColor(tone("#F5F7F7"))
                c.roundRect(x, 0, w, self.H, 4, stroke=0, fill=1)
                worst = global_status(rows, key)[0] if key else None
                if i == 0:
                    c.setFillColor(tone(SIGNS[worst]))
                    c.rect(x, 0, 3, self.H, stroke=0, fill=1)
                c.setFillColor(muted)
                c.setFont(font["bold"], 7)
                c.drawString(x + 12, self.H - 13, label)
                if key:
                    draw_sign(c, worst, x + 12, 23, 15)
                    c.setFillColor(tone(SIGNS[worst]))
                    c.setFont(font["bold"], 15)
                    c.drawString(x + 32, 25, worst)
                    at = x + 12
                    for name in SIGNS:
                        count = sum(r[key] == name for r in rows)
                        if count:
                            draw_sign(c, name, at, 7, 8)
                            text = f"{count} cluster{'s' if count > 1 else ''}" if at == x + 12 else str(count)
                            c.setFillColor(dark)
                            c.setFont(font["regular"], 8.5)
                            c.drawString(at + 11, 8, text)
                            at += 21 + c.stringWidth(text, font["regular"], 8.5)
                    continue
                known, at = [r for r in rows if r["p0"]["known"]], x + 12
                for name, count, ink in (("P0", total_p0(rows), RED), ("P1", sum(r["p1"] for r in rows), None)):
                    text = str(count) if known else "-"
                    c.setFillColor(tone(ink) if ink and count else dark)
                    c.setFont(font["bold"], 17)
                    c.drawString(at, 24, text)
                    at += c.stringWidth(text, font["bold"], 17) + 4
                    c.setFillColor(muted)
                    c.setFont(font["regular"], 9)
                    c.drawString(at, 24, name)
                    at += 30
                before = change(trend["total"], trend["complete"]) if trend else None
                if before is not None:
                    c.setFont(font["regular"], 8)
                    c.drawString(x + 12, 8, f"P0: {before:+d} since the day before" if before else "P0: same as the day before")

    def name_cell(r):
        name = skill._esc(skill.clean_text(r["cluster"]))
        return f'<a href="{skill._attr(links[r["cluster"]])}" color="{skill.BRAND}">{name}</a>' if links.get(r["cluster"]) else name

    def status_table(width):
        def number(r, key):
            if not r["p0"]["known"]:
                return Paragraph("-", style("none", 9, color=muted, alignment=1))
            count = total_p0([r]) if key == "p0" else r["p1"]
            return Paragraph(str(count), style("n" + key, 10, bool(count), tone(RED) if count and key == "p0" else
                                               dark if count else muted, alignment=1))
        data = [[Paragraph(t, head) for t in ("Cluster", "Global status", "Workload")]
                + [Paragraph(t, style("headc", 8, True, colors.white, alignment=1)) for t in ("P0", "P1")]
                + [Paragraph(t, head) for t in ("CPU", "Memory", "Cache", "Disk")]]
        for r in rows:
            data.append([Paragraph(name_cell(r), strong), Signed(r["status"], r["status"], strong),
                         Signed(r["workload"], r["workload"], body), number(r, "p0"), number(r, "p1"),
                         *(Signed(LEVELS[r[k]["level"]], skill._esc(r[k]["text"]), body, 7)
                           for k in ("cpu", "memory", "cache", "disk"))])
        t = Table(data, colWidths=[width * x for x in (.21, .11, .10, .045, .045, .09, .09, .20, .11)], repeatRows=1)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), dark), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                               ("LINEBELOW", (0, 1), (-1, -1), .5, rule), ("TOPPADDING", (0, 0), (-1, -1), 4),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 4), ("LEFTPADDING", (0, 0), (-1, -1), 6),
                               ("RIGHTPADDING", (0, 0), (-1, -1), 4)]))
        return t

    class Columns(Flowable):
        """P0 of all clusters per day, over the day columns of the table below."""
        H = 60

        def __init__(self, first, step):
            super().__init__()
            self.first, self.step = first, step

        def wrap(self, width, height):
            self.width = width
            return width, self.H

        def draw(self):
            c, top = self.canv, max([t for t in trend["total"] if t] or [1])
            c.setFillColor(dark)
            c.setFont(font["bold"], 8.5)
            c.drawString(6, 22, "All clusters")
            c.setFillColor(muted)
            c.setFont(font["regular"], 7.5)
            c.drawString(6, 11, "P0 findings per day")
            c.setStrokeColor(rule)
            c.line(self.first, 3, self.first + self.step * len(trend["days"]), 3)
            for i, value in enumerate(trend["total"]):
                mid, last = self.first + self.step * (i + .5), i == len(trend["total"]) - 1
                if value is None:
                    c.setFillColor(muted)
                    c.setFont(font["regular"], 7)
                    c.drawCentredString(mid, 8, "no report")
                    continue
                h, w = 40 * value / top, self.step * .5
                c.setFillColor(tone(RED if last else "#E39A9A"))
                if value:
                    c.rect(mid - w / 2, 3, w, h, stroke=0, fill=1)
                c.setFillColor(dark)
                c.setFont(font["bold"], 9)
                c.drawCentredString(mid, 3 + h + 4, str(value) + ("" if trend["complete"][i] else "*"))

    def evolution(width):
        days = trend["days"]
        first, tail = width * .22, width * .10
        step = (width - first - tail) / len(days)
        labels = [Paragraph(day_label(d), style("hd", 8, True, colors.white, alignment=1)) for d in days]
        data = [[Paragraph("Cluster", head), *labels, Paragraph("1-day change", style("hc", 8, True, colors.white, alignment=1))]]
        look = [("BACKGROUND", (0, 0), (-1, 0), dark), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (0, -1), 6), ("INNERGRID", (1, 1), (-2, -1), 1.5, colors.white),
                ("LINEBELOW", (0, 1), (0, -1), .5, rule), ("LINEBELOW", (-1, 1), (-1, -1), .5, rule)]
        for y, r in enumerate(rows, 1):
            values = trend["clusters"][r["cluster"]]
            line = [Paragraph(skill._esc(skill.clean_text(r["cluster"])), body)]
            for x, value in enumerate(values, 1):
                _, back, ink = next((h for h in HEAT if value is not None and value >= h[0]), (None, "#F2F4F4", GREY))
                look.append(("BACKGROUND", (x, y), (x, y), tone(back)))
                line.append(Paragraph("-" if value is None else str(value), style("v" + ink, 8.5, bool(value), tone(ink), alignment=1)))
            diff = change(values)
            ink = GREY if not diff else RED if diff > 0 else GREEN
            line.append(Paragraph("" if diff is None else f"{diff:+d}" if diff else "=", style("d" + ink, 8.5, bool(diff), tone(ink), alignment=1)))
            data.append(line)
        t = Table(data, colWidths=[first, *[step] * len(days), tail], repeatRows=1)
        t.setStyle(TableStyle(look))
        lead = [Paragraph("P0 evolution", title), Columns(first, step)]
        if len(rows) <= 16:
            return [KeepTogether([*lead, t])]
        return [CondPageBreak(200), *lead, t]

    class Peaks(Flowable):
        """One small chart per resource: highest peak of all the clusters each day, and its limit."""
        H = 78

        def wrap(self, width, height):
            self.width = width
            return width, self.H

        def draw(self):
            c, gap = self.canv, 14
            numbers = usage_labels(usage, lambda d: str(int(d[-2:])))
            w = (self.width - 3 * gap) / 4
            for i, r in enumerate(RESOURCES):
                x, peaks, limit = i * (w + gap), usage["peaks"][r], usage["limits"][r]
                c.setFillColor(dark)
                c.setFont(font["bold"], 8.5)
                c.drawString(x, self.H - 10, TITLES[r] + (" (I/O queue)" if r == "disk" else ""))
                c.setFillColor(muted)
                c.setFont(font["regular"], 7)
                c.drawRightString(x + w, self.H - 10, limit_label(r, usage["limits"]))
                top, step = max([limit, *(p["value"] for p in peaks if p)]) * 1.05 or 1, w / len(peaks)
                c.setStrokeColor(tone(GREY))
                c.setLineWidth(.6)
                c.setDash(2, 2)
                c.line(x, 11 + 38 * limit / top, x + w, 11 + 38 * limit / top)
                c.setDash()
                for n, p in enumerate(peaks):
                    mid, last = x + step * (n + .5), n == len(peaks) - 1
                    c.setFillColor(muted)
                    c.setFont(font["regular"], 6.5)
                    c.drawCentredString(mid, 2, numbers[n])
                    if p is None:
                        c.drawCentredString(mid, 13, "-")
                        continue
                    h, name = 38 * p["value"] / top, LEVELS[p["level"]]
                    c.setFillColor(tone((SIGNS if last else SOFT)[name]))
                    c.rect(mid - step * .32, 11, step * .64, max(h, .6), stroke=0, fill=1)
                    text, face = peak_label(r, p["value"]).rstrip("%"), font["bold" if last or p["level"] else "regular"]
                    size = c.stringWidth(text, face, 7) + 2
                    c.setFillColor(colors.white)  # keeps the number readable over the limit line
                    c.rect(mid - size / 2, 11 + max(h, .6) + 1.5, size, 7, stroke=0, fill=1)
                    c.setFillColor(dark)
                    c.setFont(face, 7)
                    c.drawCentredString(mid, 11 + max(h, .6) + 2.5, text)
                c.setStrokeColor(rule)
                c.line(x, 11, x + w, 11)

    def usage_evolution(width):
        days = usage["days"]
        moves = {r["cluster"]: resource_change(usage["clusters"][r["cluster"]]) for r in rows}
        first, tail = width * .21, width * .10 * any(moves.values())  # no column when no day can be compared
        step = (width - first - tail) / len(days)
        middle = style("hm", 8, True, colors.white, alignment=1)
        data = [[Paragraph("Hardware status", head), *(Paragraph(d, middle) for d in usage_labels(usage, day_label)), Paragraph("1-day change", middle)]]
        cell = style("cell", 7.5)
        for r in rows:
            line = usage["clusters"][r["cluster"]]
            kind = moves[r["cluster"]]
            ink = {"worse": RED, "better": GREEN}.get(kind, GREY)
            data.append([Paragraph(skill._esc(skill.clean_text(r["cluster"])), body),
                         *(Paragraph("-", style("nd", 8, color=muted)) if d is None else
                           Signed(d["status"], ", ".join(d["issues"]) or d["status"], cell, 7) for d in line),
                         Paragraph({"same": "=", None: ""}.get(kind, kind), style("u" + ink, 8.5, ink != GREY, tone(ink), alignment=1))])
        if not tail:
            data = [line[:-1] for line in data]
        t = Table(data, colWidths=[first, *[step] * len(days), *[tail] * bool(tail)], repeatRows=1)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), dark), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                               ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                               ("LEFTPADDING", (0, 0), (0, -1), 6), ("LEFTPADDING", (1, 1), (len(days), -1), 8),
                               ("RIGHTPADDING", (1, 1), (len(days), -1), 2), ("LINEBELOW", (0, 1), (-1, -1), .5, rule)]))
        lead = [Paragraph("Resource evolution", title), Paragraph("Highest peak of all the clusters, per day", small), Spacer(1, 3), Peaks(), Spacer(1, 6)]
        return [KeepTogether([*lead, t])] if len(rows) <= 16 else [CondPageBreak(220), *lead, t]

    def attention(width):
        lines = [[Signed(r["status"], name_cell(r), strong), [Paragraph(inline(t), body) for t in details[r["cluster"]]]]
                 for r in rows if details.get(r["cluster"])]
        if not lines:
            return []
        t = Table(lines, colWidths=[width * .22, width * .78])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), .5, rule),
                               ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                               ("LEFTPADDING", (0, 0), (0, -1), 6)]))
        return [CondPageBreak(90), Paragraph("What needs attention", title), t]

    margins = dict(leftMargin=16 * mm, rightMargin=16 * mm, topMargin=18 * mm, bottomMargin=16 * mm)
    size = landscape(A4)
    width = size[0] - 32 * mm

    def write(target, total):
        name = f"Project status {day}"
        story = [skill._Banner(name, skill._esc(skill.clean_text(project)), f"Generated {_now()} from the stored reports and metrics"),
                 Spacer(1, 8), Cards(), Spacer(1, 8), status_table(width),
                 *(evolution(width) if trend else []),
                 *(usage_evolution(width) if usage else []), *attention(width), Spacer(1, 8),
                 KeepTogether([Paragraph("How to read this page", style("nt", 8, True, muted, spaceAfter=2)),
                               *(Paragraph(inline(t), small) for t in notes)])]
        doc = skill._Doc(target, pagesize=size, title=name, author="MongoDB log diagnostic agent", subject=source_name,
                         header_title=name, footer_left=project or source_name, total_pages=total, **margins)
        doc.build(story, canvasmaker=skill._Canvas)
        return doc.page
    return write(str(path), write(io.BytesIO(), None))


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def total_p0(rows: list[dict]) -> int:
    return sum(len(r["p0"]["open"]) + len(r["p0"]["in_progress"]) for r in rows)


def change(values: list, complete: list | None = None) -> int | None:
    """Last day minus the day before; None when one is missing (or, for a total, incomplete)."""
    if len(values) < 2 or None in values[-2:] or (complete and not all(complete[-2:])):
        return None
    return values[-1] - values[-2]
