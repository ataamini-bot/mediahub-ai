"""In-memory campaign workbook. Only aggregates; no personal buyer data."""
from io import BytesIO

from xlsxwriter import Workbook

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
COUNTS = (
    ("joins", "عضویت جدید", "New registrations"),
    ("buyers", "خریدار یکتا", "Unique buyers"),
    ("approved", "خرید موفق", "Approved"),
    ("first", "اولین خرید", "First purchases"),
    ("repeat", "خرید مجدد", "Repeat purchases"),
    ("renewals", "تمدید اشتراک", "Renewals"),
    ("upgrades", "ارتقای پلن", "Upgrades"),
    ("rejected", "پرداخت ردشده", "Rejected"),
    ("pending", "منتظر تأیید", "Pending review"),
    ("cancelled", "سفارش لغوشده", "Cancelled checkouts"),
    ("open_orders", "سفارش باز", "Open checkouts"),
    ("commissioned", "خرید با پورسانت", "Commissioned"),
    ("uncommissioned", "خرید بدون پورسانت", "No commission"),
)
MONEY = (
    ("sales", "کل فروش", "Total sales"),
    ("credit", "از محل اعتبار", "Paid with credit"),
    ("renewal", "فروش تمدید", "Renewal sales"),
    ("commission", "پورسانت", "Commission"),
    ("after", "فروش پس از کسر پورسانت", "Sales less commission"),
)


def workbook(report, language):
    fa = language == "fa"
    col = 1 if fa else 2
    totals = report["totals"]
    units = {"irt": "تومان" if fa else "IRT", "usdt": "USDT"}
    target = BytesIO()
    with Workbook(target, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False}) as book:
        summary = book.add_worksheet("خلاصه" if fa else "Overview")
        days = book.add_worksheet("روزانه" if fa else "Daily")
        if fa:
            summary.right_to_left()
            days.right_to_left()
        for sheet in (summary, days):
            sheet.hide_gridlines(2)
            sheet.set_default_row(21)
            sheet.set_landscape()
            sheet.fit_to_pages(1, 0)
        base = {"font_name": "Tahoma", "font_size": 10, "valign": "vcenter"}
        def style(**kwargs):
            return book.add_format({**base, **kwargs})

        title = style(bold=True, bg_color="#14334B", font_color="white", font_size=13, align="center")
        header = style(bold=True, bg_color="#116B72", font_color="white", align="center", text_wrap=True)
        label = style(bg_color="#EAF3F5", font_color="#14334B", align="right" if fa else "left")
        note = style(font_color="#37546A", text_wrap=True, align="right" if fa else "left")
        date_fmt = style(num_format="yyyy-mm-dd", align="center", bg_color="#EAF3F5")
        count = style(num_format="#,##0", align="center")
        ratio = style(num_format="0.00%", align="center", bold=True)
        cash = {"irt": style(num_format="#,##0.####", align="center"),
                "usdt": style(num_format="#,##0.0000", align="center")}
        summary.set_column("A:A", 31)
        summary.set_column("B:C", 24)
        summary.set_row(0, 34)
        summary.merge_range("A1:C1", "", title)
        summary.write_string(0, 0, report["name"], title)
        start = report["start"] or ("از ابتدا" if fa else "All time")
        summary.merge_range("A2:C2", f"{start}  →  {report['end']}  ·  {report['timezone']}", label)
        summary.merge_range("A4:C4", "جذب کاربر و خرید" if fa else "Acquisition & purchases", header)
        rows = [COUNTS[0], ("converted", "اعضای جدید با خرید", "New members who bought"),
                ("conversion_pct", "نرخ تبدیل اعضای جدید", "New member conversion"), *COUNTS[1:]]
        for i, metric in enumerate(rows, 4):
            value = totals[metric[0]]
            summary.write_string(i, 0, metric[col], label)
            summary.merge_range(i, 1, i, 2, "", count)
            if value is None:
                summary.write_string(i, 1, "—", count)
            elif metric[0] == "conversion_pct":
                summary.write_number(i, 1, float(value) / 100, ratio)
            else:
                summary.write_number(i, 1, value, count)

        line = 5 + len(rows)
        summary.write_row(line, 0, ["فروش" if fa else "Sales", *units.values()], header)
        for i, metric in enumerate(MONEY, line+1):
            summary.write_string(i, 0, metric[col], label)
            for j, unit in enumerate(units, 1):
                summary.write_number(i, j, float(totals[f"{metric[0]}_{unit}"]), cash[unit])
        foot = line + len(MONEY) + 2
        summary.set_row(foot, 52)
        summary.merge_range(foot, 0, foot, 2, (
            "نرخ تبدیل: سهم اعضای تازه که تا پایان بازه خرید کردند. اعتبار و تمدید زیرمجموعهٔ فروش‌اند. "
            "برگهٔ روزانه فقط روزهای دارای رویداد را نشان می‌دهد. جمع خریداران روزانه ممکن است تکراری باشد."
            if fa else "Conversion: new registrants who bought by period end. Credit and renewals are included in sales. "
            "Only days with events appear. The same buyer can appear on multiple days."), note)

        days.freeze_panes(1, 1)
        days.set_column(0, 0, 18)
        days.set_column(1, len(COUNTS), 16)
        days.set_column(len(COUNTS)+1, len(COUNTS)+len(MONEY)*2, 22)
        days.set_row(0, 45)
        fields = [(m[0], m[col], count) for m in COUNTS]
        fields += [(f"{m[0]}_{u}", f"{m[col]} ({unit})", cash[u])
                   for u, unit in units.items() for m in MONEY]
        days.write_row(0, 0, ["روز (تهران)" if fa else "Day (Tehran)", *(f[1] for f in fields)], header)
        for i, row in enumerate(report["daily"], 1):
            days.write_datetime(i, 0, row["date"], date_fmt)
            for j, (field, _, fmt) in enumerate(fields, 1):
                days.write_number(i, j, float(row[field]), fmt)
        if report["daily"]:
            days.autofilter(0, 0, len(report["daily"]), len(fields))
    return target.getvalue()
