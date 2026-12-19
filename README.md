# StaySync — Real-Time Journey-to-Stay Disruption Engine

StaySync bridges the real-time gap between **traveler journeys** (trains, flights, cancellations, diversions, weather alerts, group size changes, group replanning) and **hotel operations** (room allocation, housekeeping, kitchen/food service, staffing roster, inventory, revenue recovery) over a single live **Server-Sent Events (SSE)** event bus backed by **SQLite**.

Zero external dependencies — Python 3.8+ standard library only.

## Run Locally

```bash
python app.py
```

Open:
- Command Bridge (unified): http://localhost:8000/
- Traveler & Group Portal: http://localhost:8000/traveler
- Hotel Operations Console: http://localhost:8000/hotel
- Live API & Event Bus: http://localhost:8000/integrations
- Health probe: http://localhost:8000/health

Open `/traveler` and `/hotel` in two side-by-side browser tabs to watch updates sync instantaneously over SSE.

## Run Automated Tests

```bash
python -m unittest test_app.py -v
```

## External Integration Webhooks

Trigger disruptions from any rail API, flight tracker, weather feed, or PMS:

```bash
# Multi-signal disruption webhook
curl -X POST http://localhost:8000/api/disruption \
  -H "Content-Type: application/json" \
  -d '{"mode":"flight","ref":"AI-865","status":"cancelled","weather":"fog","minutes":480,"size":8}'

# Backward-compatible simple delay trigger
curl -X POST http://localhost:8000/api/delay \
  -H "Content-Type: application/json" \
  -d '{"minutes":150}'
```

Optional: set `STAYSYNC_API_KEY` in production to require the `X-API-Key` header on `POST /api/disruption`.

## API Reference

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/health`, `/api/health` | Liveness check, uptime, SSE client count |
| `GET` | `/api/state` | Current state snapshot + computed ops plan |
| `GET` | `/api/events` | Real-time SSE stream (`event: state`) |
| `POST` | `/api/disruption` | Multi-signal rail/flight/weather/group webhook |
| `POST` | `/api/delay` | Set delay minutes (`mode`, `ref`, `status` optional) |
| `POST` | `/api/group` | Change group size (`{"size": 6}`) |
| `POST` | `/api/weather` | Preset (`clear`/`rain`/`fog`/`storm`) or `{"refresh": true, "city": "Jaipur"}` (Open-Meteo live) |
| `POST` | `/api/vote` | Cast group replan vote (`{"id": "late", "voter": "Aarav"}`) |
| `POST` | `/api/simulate` | Simulate majority consensus vote |
| `POST` | `/api/ticket/ack` | Hotel confirms action (`{"id": "ROOMS", "status": "done"}`) |
| `POST` | `/api/room/update` | Override room status (`{"room": "201", "status": "held"}`) |
| `POST` | `/api/scenario` | Load demo preset (`on_time`, `delayed_train`, `cancelled_flight`, `storm_shrink`, `peak_surge`) |
| `POST` | `/api/reset` | Reset to clean baseline |

## Deploy Live

All deployment configs are included:

### Streamlit Community Cloud (Fastest Free Live Demo)
1. Push the contents of this `staysync/` folder to a GitHub repository (with `streamlit_app.py`, `core.py`, `requirements.txt`, and `.streamlit/config.toml` at the repo root).
2. Go to [share.streamlit.io](https://share.streamlit.io/) and click **Create app** → **Deploy a public app from GitHub**.
3. Select your repository, branch `main`, and set **Main file path** to `streamlit_app.py`.
4. Click **Deploy!**

You can also run the Streamlit edition locally:
```bash
streamlit run streamlit_app.py
```

### Render (Blueprint / Web Service — REST + SSE Webhook API)
1. Push this `staysync/` folder to a GitHub repo.
2. On Render: **New → Blueprint** (uses `render.yaml`) or **New → Web Service** (Build: blank, Start: `python app.py`, Health Check: `/health`).

### Railway
1. Connect the GitHub repo — `railway.json` and `Dockerfile` are auto-detected.

### Fly.io
```bash
fly launch --copy-config
fly deploy
```

### Docker / Cloud Run / VPS
```bash
docker build -t staysync .
docker run -p 8000:8000 -v staysync_data:/data staysync
```

## Environment Variables

- `PORT` — HTTP port (default `8000`, read automatically on Render/Railway/Fly)
- `HOST` — Bind address (default `0.0.0.0`)
- `DB_PATH` — SQLite file path (default `./staysync.db`)
- `STAYSYNC_API_KEY` — Optional secret protecting `POST /api/disruption` via `X-API-Key`
- `STAYSYNC_LOG_REQUESTS` — Set `1` to enable HTTP access logs
