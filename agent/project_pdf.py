"""PDF of the project status page: figures of the day, status table, P0 evolution, then the P0 details.

Drawn with the theme, fonts and page frame of the ``report-pdf`` skill. The status signs are drawn, not typed: no
usual text font has coloured signs. Data and texts come from :mod:`agent.project_summary`; nothing is read here.
"""
from __future__ import annotations

import io
from datetime import date

RED, ORANGE, GREEN, GREY = "#C62828", "#E8750A", "#1E8E3E", "#889397"
SIGNS = {"Critical": RED, "Warning": ORANGE, "OK": GREEN, "Unknown": GREY}
LEVELS = {0: "OK", 1: "Warning", 2: "Critical", None: "Unknown"}
HEAT = ((5, "#8E1616", "#FFFFFF"), (3, "#D14343", "#FFFFFF"), (2, "#F4B4B4", "#001E2B"), (1, "#FBDEDE", "#001E2B"),
        (0, "#E6F4EA", "#1E6B34"))  # P0 of a cluster in one day: at least, background, text


def day_label(day: str, sep: str = " ") -> str:
    d = date.fromisoformat(day)
    return f"{d:%a}{sep}{d.day} {d:%b}"


def build(path, *, rows: list[dict], day: str, project: str, links: dict, status: str, trend: dict | None,
          details: dict, notes: list[str], source_name: str) -> int:
    """Write the PDF; returns the number of pages. ``rows`` are sorted, ``links``: cluster -> relative link."""
    from . import report_pdf_export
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
        """Global status, clusters by status, P0 and P1 of the day."""
        H = 50

        def wrap(self, width, height):
            self.width = width
            return width, self.H

        def draw(self):
            c, gap = self.canv, 8
            w = (self.width - 3 * gap) / 4
            p0, before = total_p0(rows), change(trend["total"], trend["complete"]) if trend else None
            for i, label in enumerate(("GLOBAL STATUS", f"{len(rows)} CLUSTERS", "P0 FINDINGS", "P1 FINDINGS")):
                x = i * (w + gap)
                c.setFillColor(tone("#F5F7F7"))
                c.roundRect(x, 0, w, self.H, 4, stroke=0, fill=1)
                accent = {0: SIGNS[status], 2: RED if p0 else GREEN}.get(i)
                if accent:
                    c.setFillColor(tone(accent))
                    c.rect(x, 0, 3, self.H, stroke=0, fill=1)
                c.setFillColor(muted)
                c.setFont(font["bold"], 7)
                c.drawString(x + 12, self.H - 14, label)
                if i == 0:
                    draw_sign(c, status, x + 12, 11, 18)
                    c.setFillColor(tone(SIGNS[status]))
                    c.setFont(font["bold"], 17)
                    c.drawString(x + 36, 14, status)
                elif i == 1:
                    at = x + 12
                    for name in SIGNS:
                        count = sum(r["status"] == name for r in rows)
                        if count:
                            draw_sign(c, name, at, 14, 12)
                            c.setFillColor(dark)
                            c.setFont(font["bold"], 15)
                            c.drawString(at + 16, 14.5, str(count))
                            at += 24 + c.stringWidth(str(count), font["bold"], 15)
                else:
                    known = [r["p0" if i == 2 else "p1"] for r in rows if r["p0"]["known"]]
                    text = "-" if not known else str(p0 if i == 2 else sum(known))
                    c.setFillColor(tone(RED) if i == 2 and p0 else dark)
                    c.setFont(font["bold"], 20)
                    c.drawString(x + 12, 12, text)
                    if i == 2 and before is not None:
                        c.setFillColor(muted)
                        c.setFont(font["regular"], 8)
                        c.drawString(x + 18 + c.stringWidth(text, font["bold"], 20), 13,
                                     f"{before:+d} since the day before" if before else "same as the day before")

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
        data = [[Paragraph(t, head) for t in ("Cluster", "Status")]
                + [Paragraph(t, style("headc", 8, True, colors.white, alignment=1)) for t in ("P0", "P1")]
                + [Paragraph(t, head) for t in ("CPU", "Memory", "Cache", "Disk")]]
        for r in rows:
            data.append([Paragraph(name_cell(r), strong), Signed(r["status"], r["status"], strong), number(r, "p0"), number(r, "p1"),
                         *(Signed(LEVELS[r[k]["level"]], skill._esc(r[k]["text"]), body, 7)
                           for k in ("cpu", "memory", "cache", "disk"))])
        t = Table(data, colWidths=[width * x for x in (.22, .11, .05, .05, .12, .12, .20, .13)], repeatRows=1)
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
                 *(evolution(width) if trend else []), *attention(width), Spacer(1, 8),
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
