#!/usr/bin/env python3
"""Merge TSP share prices into a historical CSV from the browser or a local export."""

import argparse
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import fcntl
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

URL = "https://www.tsp.gov/share-price-history/"
CORE_FUNDS = {"G Fund", "F Fund", "C Fund", "S Fund", "I Fund"}
FIVE_DAYS = re.compile(r"(?:last\s+)?5\s+days?", re.I)


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return datetime.strptime(value, "%b %d, %Y").date()


def read_prices(path: Path, *, recent: bool = False):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, strict=True)
        header = [column.strip() for column in next(reader, [])]
        funds = header[1:]
        if len(set(funds)) != len(funds) or not CORE_FUNDS.issubset(funds):
            raise ValueError(f"{path.name} has missing or duplicate fund columns.")
        if recent and not FIVE_DAYS.fullmatch(header[0]):
            raise ValueError(f"Expected a 5 days export, got {header[0]!r}.")

        prices = {}
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            # TSP omits trailing Lifecycle columns on some historical rows.
            if len(row) > len(header):
                raise ValueError(f"{path.name} has an invalid row at line {reader.line_num}.")
            price_date = parse_date(row[0].strip())
            if price_date in prices:
                raise ValueError(f"{path.name} repeats {price_date}.")
            values = dict(zip(funds, (cell.strip() for cell in row[1:])))
            if not CORE_FUNDS.issubset(values):
                raise ValueError(f"{path.name} is missing core fund prices on {price_date}.")
            for fund, value in values.items():
                if value or fund in CORE_FUNDS:
                    try:
                        price = Decimal(value)
                        if not price.is_finite() or price <= 0:
                            raise InvalidOperation
                    except InvalidOperation:
                        raise ValueError(f"Invalid price for {fund} on {price_date}.") from None
            prices[price_date] = values

    if not prices:
        raise ValueError(f"{path.name} contains no price rows.")
    return funds, prices


def download_csv(output: Path, headless: bool) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        page = browser.new_page(accept_downloads=True)
        page.set_default_timeout(20_000)
        response = page.goto(URL, wait_until="domcontentloaded", timeout=30_000)
        if response is not None and not response.ok:
            raise ValueError(f"TSP returned HTTP {response.status}.")

        from time import monotonic
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        tab = page.get_by_role("tab", name="All share prices", exact=True)
        selected = page.get_by_role("tab", name="All share prices", exact=True, selected=True)
        tab.wait_for(state="visible")
        graph = "svg.highcharts-root path.highcharts-graph:visible"
        print("Waiting for the initial Lifecycle chart to draw...", flush=True)
        lifecycle = page.get_by_role("tabpanel", name="Lifecycle funds")
        lifecycle.locator(graph).first.wait_for(state="visible", timeout=30_000)
        print("Initial chart drawn. Switching tabs.", flush=True)

        # TSP can display the tab before it responds to clicks.
        deadline = monotonic() + 30
        while not selected.is_visible():
            if monotonic() >= deadline:
                raise ValueError("TSP did not activate the All share prices tab.")
            tab.click(timeout=5_000)
            try:
                selected.wait_for(state="visible", timeout=2_000)
            except PlaywrightTimeout:
                continue

        panel = page.get_by_role("tabpanel", name="All share prices")
        panel.wait_for(state="visible")

        applied = panel.get_by_role(
            "button", name=re.compile(r"^(?:Last\s+)?5\s+days?\b", re.I)
        )
        if not applied.is_visible():
            # The button name includes the selected range and the dropdown icon.
            period = panel.get_by_role("button", name=re.compile(
                r"YTD|year.to.date|last .*days?|months?|years?|all time|specific day|custom date",
                re.I,
            ))
            period.click()
            panel.locator("label").filter(
                has_text=re.compile(r"^\s*5 days\s*$", re.I)
            ).click()
        applied.wait_for(state="visible")

        print("Waiting for the All share prices chart to draw...", flush=True)
        panel.locator(graph).first.wait_for(state="visible", timeout=30_000)
        print("All-prices chart drawn. Opening Actions.", flush=True)
        page.get_by_role("button", name="Actions", exact=True).click()
        with page.expect_download(timeout=30_000) as pending:
            page.get_by_role("menuitem", name="Download CSV", exact=True).click()
        pending.value.save_as(output)


def merge_history(
    export: Path, history: Path, candidate: Path, *, require_five_days: bool = True
) -> bool:
    recent_funds, recent_prices = read_prices(export, recent=require_five_days)
    if history.exists():
        funds, prices = read_prices(history)
    else:
        funds, prices = [], {}

    funds.extend(fund for fund in recent_funds if fund not in funds)
    for price_date, values in recent_prices.items():
        prices.setdefault(price_date, {}).update(values)

    with candidate.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target, lineterminator="\n")
        writer.writerow(["Date", *funds])
        for price_date, values in sorted(prices.items()):
            writer.writerow([price_date.isoformat(), *(values.get(fund, "") for fund in funds)])

    # Refresh only the README belonging to the repository's published dataset.
    root = Path(__file__).resolve().parent
    if history.resolve() == root / "data" / "tsp-share-price-history.csv":
        readme = root / "README.md"
        original = readme.read_text(encoding="utf-8")
        updated = re.sub(
            r"(?m)^\*\*Latest price date:\*\* \d{4}-\d{2}-\d{2} <!-- latest-price-date -->$",
            f"**Latest price date:** {max(prices).isoformat()} <!-- latest-price-date -->",
            original,
        )
        if updated != original:
            staged = candidate.parent / "README.md"
            staged.write_text(updated, encoding="utf-8")
            staged.replace(readme)

    if history.exists() and candidate.read_bytes() == history.read_bytes():
        return False
    candidate.replace(history)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("tsp-share-price-history.csv"))
    parser.add_argument("--input-csv", type=Path, help="Merge a local TSP CSV without opening a browser.")
    parser.add_argument("--headless", action="store_true", help="Hide the browser window.")
    args = parser.parse_args()

    history = args.output.resolve()
    try:
        if args.input_csv and args.input_csv.resolve() == history:
            raise ValueError("Choose separate paths for the input export and historical CSV.")
        history.parent.mkdir(parents=True, exist_ok=True)
        # Lock the output directory without leaving a lock file in the repository.
        with TemporaryDirectory(dir=history.parent) as temporary:
            lock = os.open(history.parent, os.O_RDONLY)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                workspace = Path(temporary)
                export = args.input_csv
                if export is None:
                    try:
                        from playwright.sync_api import Error as PlaywrightError
                    except ImportError:
                        raise ValueError("Install Playwright or provide an export with --input-csv.") from None
                    export = workspace / "download.csv"
                    try:
                        download_csv(export, args.headless)
                    except PlaywrightError as error:
                        raise ValueError(str(error)) from error
                changed = merge_history(
                    export, history, workspace / "merged.csv",
                    require_five_days=args.input_csv is None,
                )
            finally:
                os.close(lock)
    except (OSError, ValueError, csv.Error) as error:
        parser.exit(1, f"TSP update failed: {error}\n")
    print(f"{'Updated' if changed else 'No changes to'} {history}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
