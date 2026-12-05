"""Exports daily taxi figures for a period as JSON and uploads the file to Dropbox.

A Power Automate cloud flow watches the Dropbox folder and e-mails the first rows.
"""
import argparse
import json
import logging
import os
import urllib.request
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from integrations.common.reader import read_table

log = logging.getLogger("pa_export")

UPLOAD_URL = "https://content.dropboxapi.com/2/files/upload"


def build_export(start=None, end=None, days=7):
    """Returns the export document for [start, end]; by default the last `days` days with data."""
    taxi = read_table("FactTaxiDaily")
    zones = read_table("DimZone")[["zone_key", "zone", "borough"]]
    taxi["date"] = pd.to_datetime(taxi["date_key"].astype(str), format="%Y%m%d").dt.date
    end = end or taxi["date"].max()
    start = start or end - timedelta(days=days - 1)
    if start > end:
        raise ValueError(f"start {start} is after end {end}")

    rows = (
        taxi[(taxi["date"] >= start) & (taxi["date"] <= end)]
        .merge(zones, on="zone_key", how="left")
        .assign(revenue_per_trip=lambda d: (d["total_amount"] / d["trips"]).round(2))
        .sort_values(["date", "trips"], ascending=[False, False])
    )
    rows = rows[["date", "zone", "borough", "trips", "total_amount", "revenue_per_trip", "avg_duration_min"]]
    rows["date"] = rows["date"].astype(str)
    return {
        "dataset": "NYC yellow taxi, daily per pickup zone (wh_gold.FactTaxiDaily)",
        "period_start": str(start),
        "period_end": str(end),
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "row_count": len(rows),
        "total_trips": int(rows["trips"].sum()),
        # to_json turns numpy numbers and NaN into plain JSON numbers and null
        "rows": json.loads(rows.to_json(orient="records")),
    }


def file_name(doc):
    # The generation time keeps every name new, so the flow's "file created" trigger fires each run.
    stamp = doc["generated_at"].replace(":", "").replace("-", "")
    return f"taxi_daily_{doc['period_start']}_{doc['period_end']}_{stamp}.json"


def upload(data, path, token):
    """Uploads bytes to Dropbox at `path`; returns Dropbox's file metadata."""
    request = urllib.request.Request(
        UPLOAD_URL,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
            "Dropbox-API-Arg": json.dumps({"path": path, "mode": "add", "autorename": True}),
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, help="first day, YYYY-MM-DD")
    parser.add_argument("--end", type=date.fromisoformat, help="last day, YYYY-MM-DD (default: newest day)")
    parser.add_argument("--days", type=int, default=7, help="period length when --start is not given")
    parser.add_argument("--out", default="exports", help="local folder for a copy of the file")
    parser.add_argument("--no-upload", action="store_true", help="write the local file only")
    args = parser.parse_args(argv)

    doc = build_export(args.start, args.end, args.days)
    name = file_name(doc)
    data = json.dumps(doc, indent=2).encode("utf-8")
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, name), "wb") as f:
        f.write(data)
    log.info("Exported %s rows for %s to %s into %s", doc["row_count"], doc["period_start"], doc["period_end"], name)

    if args.no_upload:
        return
    # shortcut: a console-generated token expires after 4 hours; use a refresh token for unattended runs
    token = os.environ.get("DROPBOX_ACCESS_TOKEN")
    if not token:
        parser.error("DROPBOX_ACCESS_TOKEN is not set (or pass --no-upload)")
    folder = os.environ.get("DROPBOX_FOLDER", "/taxi-exports").rstrip("/")
    meta = upload(data, f"{folder}/{name}", token)
    log.info("Uploaded to Dropbox: %s (%s bytes)", meta["path_display"], meta["size"])


if __name__ == "__main__":
    main()
