# External integrations

Three integrations run outside Fabric and read the gold layer of the warehouse.

1. **Weather → time-series database → Grafana.** Weather is ingested in Fabric and enriched with
   taxi and air-quality data. A job copies it periodically into TimescaleDB, and a Grafana
   dashboard analyses it.
2. **Data-quality bot.** A Telegram bot runs Great Expectations checks on the gold tables on
   request and replies with a report.
3. **Power Automate.** A script exports a period of daily taxi figures as a JSON file and uploads
   it to Dropbox. A cloud flow picks up the new file, e-mails the first rows and sends a mobile
   notification.

```mermaid
flowchart LR
    OM[Open-Meteo API] -- "nb_weather_raw<br/>then df_weather" --> B[(lh_bronze)]
    B -- nb_silver_weather --> S[(lh_silver)]
    S -- nb_gold_load --> G[(wh_gold<br/>vw_weather_enriched)]
    G -- "weather_sync<br/>every 60 min" --> T[(TimescaleDB)]
    T --> GR[Grafana dashboard]
    G -- "Great Expectations" --> BOT[dq_bot]
    U[You, in Telegram] -- "/quality" --> BOT
    BOT -- "summary + HTML report" --> U
    G -- "pa_export<br/>JSON for a period" --> DB[(Dropbox)]
    DB -- "file created" --> PA[Power Automate flow]
    PA --> M[Gmail e-mail] & N[Telegram alert to super-admin]
```

## Weather in Fabric

| Item | Role |
|---|---|
| `nb_weather_raw` | Calls the Open-Meteo archive API (free, no key) for hourly temperature, precipitation, wind speed and humidity in New York City, and lands the raw JSON in `lh_bronze.weather_raw_json`, one row per year |
| `df_weather` (Dataflow Gen2) | Shapes that JSON into the table `lh_bronze.weather_hourly_raw` |
| `nb_silver_weather` | Types and deduplicates into `lh_silver.weather_hourly`; adds the New York calendar day |
| `FactWeatherHourly` | Gold table, one row per hour (UTC) |
| `vw_weather_enriched` | Each weather hour with that day's taxi trips, PM2.5 and NO2 |

All of them run as part of `pl_master`. The API is called from a notebook because requests to
Open-Meteo from a Dataflow Gen2 fail in the Fabric service; the dataflow reads only from the
lakehouse and needs no web connection.

Taxi data is published about two months late, so `trips_day` is empty for recent hours and is
filled in on a later run.

## Run the stack

Requirements: Docker Desktop.

```bash
cp .env.example .env      # then set POSTGRES_PASSWORD and GRAFANA_ADMIN_PASSWORD
docker compose up -d --build
```

| Service | What it does |
|---|---|
| `timescaledb` | Time-series database with the hypertable `weather_enriched` |
| `weather_sync` | Copies `vw_weather_enriched` into TimescaleDB every `SYNC_INTERVAL_MINUTES` (default 60) |
| `grafana` | Dashboard at <http://localhost:3000> (user `admin`, password from `.env`) |
| `dq_bot` | Telegram bot; stays off while `TELEGRAM_BOT_TOKEN` is empty |
| `pa_export` | One-off JSON export to Dropbox; started only with `docker compose run` |

### Sample mode and Fabric mode

`DATA_SOURCE` in `.env` chooses where the data comes from.

- `sample` (default) reads the small files in `integrations/sample/`. Everything works without
  any Fabric access, which is useful for a demonstration.
- `fabric` reads `wh_gold` with a service principal. Fill in the `FABRIC_*` variables first.

### Connect to Fabric with a service principal

1. In Microsoft Entra ID, register an application and create a client secret. Note the tenant ID,
   client ID and secret.
2. In the Fabric admin portal, enable **Service principals can use Fabric APIs** for that
   application (or a security group containing it).
3. In the workspace, **Manage access** → add the application with the **Viewer** role.
4. Open `wh_gold` → **Settings** → **SQL endpoint** and copy the SQL connection string
   (it ends in `.datawarehouse.fabric.microsoft.com`).
5. In `.env` set `DATA_SOURCE=fabric`, `FABRIC_SQL_ENDPOINT`, `FABRIC_TENANT_ID`,
   `FABRIC_CLIENT_ID` and `FABRIC_CLIENT_SECRET`, then run `docker compose up -d`.

The sync never deletes rows, so sample rows stay in the database after a switch to Fabric mode.
When changing `DATA_SOURCE`, start from an empty database: `docker compose down -v`, then
`docker compose up -d`.

Fabric mode was verified on 2026-11-24: the sync copied 25,272 hourly rows from
`vw_weather_enriched`, and all 46 quality checks passed on the seven warehouse tables.

## How the sync works

Every cycle the job reads the whole `vw_weather_enriched` view (about 9,000 rows per year of
history) and upserts it by timestamp. A full upsert is used on purpose: enrichment arrives late.
A weather hour is copied first without taxi trips, and the trip count for that day appears in the
warehouse about two months later; re-reading everything guarantees those rows are filled in.

If the warehouse or the database is unreachable, the cycle is logged as failed and the job tries
again at the next interval.

## Grafana dashboard

*NYC weather, mobility and air quality* opens as the home dashboard.

| Panel | Shows |
|---|---|
| Latest weather hour loaded, Hours loaded | Whether the sync is keeping up |
| Temperature | Hourly temperature |
| Precipitation per day | Daily rainfall |
| Air quality and temperature | Daily PM2.5 and NO2 against temperature (days are New York days) |
| Taxi trips and precipitation | Do people take more taxis when it rains? |
| Wind speed and humidity | Hourly wind and humidity |

Use the time picker to zoom in. The data source and the dashboard are provisioned from
`grafana/provisioning/`, so nothing is configured by hand.

## Data-quality bot

### Set up

1. In Telegram, talk to **@BotFather**, send `/newbot`, and copy the token into
   `TELEGRAM_BOT_TOKEN` in `.env`.
2. Run `docker compose up -d dq_bot`, open your bot and send `/start`. It replies with your chat ID.
3. Put that ID in `TELEGRAM_ALLOWED_CHAT_IDS` (comma-separated for several people) and run
   `docker compose up -d dq_bot` again.

Only chats on the list can run checks; everyone else gets "Not authorised".

### Use

| Command | Result |
|---|---|
| `/quality` | Checks every gold table |
| `/quality FactTaxiDaily` | Checks one table |

The bot replies with a summary — one line per table, then each failed check with what was
observed — and attaches `quality_report.html` with every check of every table.

```
Data quality: 1 of 7 tables have failures ❌

✅ DimDate: 5/5 checks, 1,055 rows
❌ FactTaxiDaily: 9/10 checks, 240,118 rows
…

Failures:
• FactTaxiDaily.date_key — expect_column_values_to_not_be_null — 3 bad rows (0.00%)
```

### What is checked

| Kind | Checks |
|---|---|
| Completeness | Tables are not empty; key columns have no nulls |
| Uniqueness | Keys are unique (`date_key` + `zone_key`, `date_key` + `location_id` + `pollutant`, …) |
| Validity | Trips ≥ 1; amounts ≥ 0; pollutant is one of PM2.5, NO2, O3; values between 0 and 500 µg/m³; FX rate between 0.8 and 1.6; humidity 0–100 % |
| Distribution | Mean revenue per trip between 5 and 150 USD; median trips per zone-day in range; mean PM2.5 between 2 and 35 µg/m³ and its 95th percentile under 100; FX rate actually varies; mean temperature in range |
| Freshness (Fabric mode only) | Newest taxi day within 120 days; newest air-quality day within 14 days |

The checks are defined with Great Expectations in `integrations/dq_bot/suites.py`.

## Power Automate: JSON export, e-mail and notification

### The export

`integrations/pa_export/export.py` reads `FactTaxiDaily` and `DimZone`, keeps the days of the
chosen period, and writes one JSON file:

```json
{
  "dataset": "NYC yellow taxi, daily per pickup zone (wh_gold.FactTaxiDaily)",
  "period_start": "2026-09-24",
  "period_end": "2026-09-30",
  "generated_at": "2026-12-07T09:15:02Z",
  "row_count": 1820,
  "total_trips": 812345,
  "rows": [
    {"date": "2026-09-30", "zone": "JFK Airport", "borough": "Queens", "trips": 5682,
     "total_amount": 383853.53, "revenue_per_trip": 67.56, "avg_duration_min": 26.22}
  ]
}
```

Rows are sorted newest day first, then busiest zone first, so the first rows are the most
interesting ones. A copy is kept in `exports/`, and the file is uploaded with the Dropbox
`files/upload` API. The file name contains the generation time, so every run creates a new file
and the flow's trigger fires every time.

```bash
docker compose run --rm pa_export                                  # last 7 days with data
docker compose run --rm pa_export python -m integrations.pa_export.export --start 2026-09-01 --end 2026-09-07
docker compose run --rm pa_export python -m integrations.pa_export.export --no-upload   # local file only
```

### Dropbox app (once)

1. At <https://www.dropbox.com/developers/apps> choose **Create app** → **Scoped access** →
   **App folder**, and name it, for example `fabric-taxi-export`.
2. On the **Permissions** tab tick `files.content.write` and `files.content.read`, then **Submit**.
3. On the **Settings** tab, under **Generated access token**, click **Generate**. Put the token in
   `.env` as `DROPBOX_ACCESS_TOKEN`. It is valid for 4 hours, so generate it shortly before use.

With an app folder, `DROPBOX_FOLDER=/taxi-exports` is stored in your Dropbox as
`/Apps/fabric-taxi-export/taxi-exports`. That is the folder the flow watches.

### The cloud flow

Power Automate needs a work or school account. The flow **Taxi export to email** was created at
<https://make.powerautomate.com> → **Create** → **Automated cloud flow**.

| # | Step | Settings |
|---|---|---|
| 1 | Dropbox — **When a file is created** | Folder `/Apps/fabric-taxi-export/taxi-exports` |
| 2 | Data Operation — **Compose**, renamed `Export` | `json(triggerBody())` — the trigger already returns the file content |
| 3 | Data Operation — **Create HTML table** | From `take(outputs('Export')['rows'], 10)`; columns automatic |
| 4 | Data Operation — **Compose**, renamed `Styled table` | Adds borders, header colour and padding; expression below |
| 5 | Gmail — **Send email (V2)** | To: the recipients. Subject and body below. The connection uses your own Google OAuth app (see below) |
| 6 | Telegram Bot — **Send Message**, renamed `Notify super-admin on Telegram` | Bot token of the project bot; Chat ID of the super-admin; text below |

Step 4:

```text
replace(replace(replace(body('Create_HTML_table'),'<table>','<table style="border-collapse:collapse;font-family:Arial,sans-serif;font-size:13px">'),'<th>','<th style="background:steelblue;color:white;padding:6px 10px;text-align:left">'),'<td>','<td style="border:1px solid silver;padding:6px 10px">')
```

Subject (contains the date):

```text
concat('NYC taxi export ', outputs('Export')['period_start'], ' to ', outputs('Export')['period_end'], ' - sent ', formatDateTime(utcNow(), 'yyyy-MM-dd'))
```

Body:

```text
concat('<h2>NYC taxi export</h2><p>Period <b>', outputs('Export')['period_start'], '</b> to <b>', outputs('Export')['period_end'], '</b>: ', string(outputs('Export')['row_count']), ' rows, ', string(outputs('Export')['total_trips']), ' trips</p><p>First 10 rows, newest day and busiest zone first:</p>', outputs('Styled_table'), '<p style="color:gray">Generated ', outputs('Export')['generated_at'], ' from the wh_gold warehouse</p>')
```

Telegram message to the super-admin (a fixed chat ID; Telegram pushes it to the admin's phone):

```text
concat('New taxi export ', outputs('Export')['period_start'], ' to ', outputs('Export')['period_end'], ', ', string(outputs('Export')['row_count']), ' rows, ', string(outputs('Export')['total_trips']), ' trips. Emailed to the team.')
```

**Gmail with your own Google app.** With Google's shared app, a personal `@gmail.com` connection
may only be combined with connectors Google approves; Dropbox is not one of them, so the flow
cannot be turned on. Connecting Gmail with **Bring your own application** removes that limit:

1. In Google Cloud, create a project, enable the **Gmail API**, and configure the OAuth consent
   screen as **External** in testing mode. Add your Gmail address under **Audience → Test users**.
2. Create an OAuth client of type **Web application** with the redirect URIs
   `https://global.consent.azure-apim.net/redirect` and
   `https://global.consent.azure-apim.net/redirect/gmail`.
3. In the flow's Gmail connection, choose **Bring your own application** and paste the client ID
   and secret. Google warns that the app is unverified; continue.

**Why Telegram for the notification.** The Power Automate mobile app, and with it **Send me a mobile
notification**, was retired on 31 August 2026. The Telegram Bot connector sends the alert to the
super-admin's phone instead. It is a premium connector, so the flow owner needs Power Automate
Premium (a 90-day trial works). The Mail connector is not used because it is restricted for new
tenants.

**Expression editor tip.** The new designer sometimes shows "This expression has a problem" for a
valid expression right after typing. Click into the expression, press End, and click **Add**
again.

### Run it

1. In the flow, click **Test** → **Manually**.
2. Run `docker compose run --rm pa_export`.
3. Within a few minutes the run appears in the flow's run history, the e-mail arrives and the
   phone shows the notification. Dropbox triggers are polled, so a short delay is normal.

## Tests

```bash
docker compose run --rm weather_sync python -m pytest integrations/tests -q
```

The sync tests empty and refill the `weather_enriched` table of the running stack; the next sync
cycle restores it. The tests cover the full upsert, late-arriving taxi data, updates of changed rows, survival of
a failed cycle, every suite on good data and on deliberately broken data, the message length limit,
the chat allow-list, and the export's period, ordering and upload request.
