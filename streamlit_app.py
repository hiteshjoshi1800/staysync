"""StaySync — Streamlit Community Cloud Entrypoint.

Reuses core.py (zero-dependency domain engine + SQLite persistence + Open-Meteo weather)
so the same repo deploys seamlessly to:
  - Streamlit Community Cloud:  streamlit run streamlit_app.py
  - Render / Railway / Fly / Docker (REST + SSE webhook API):  python app.py
"""

from __future__ import annotations

import json
import os
import tempfile

import streamlit as st

# Ensure SQLite DB path is always writable on ephemeral cloud hosts
if not os.environ.get("DB_PATH"):
    default_dir = os.path.dirname(os.path.abspath(__file__))
    if os.access(default_dir, os.W_OK):
        os.environ["DB_PATH"] = os.path.join(default_dir, "staysync.db")
    else:
        os.environ["DB_PATH"] = os.path.join(tempfile.gettempdir(), "staysync.db")

from core import StaySyncStore, fetch_live_weather  # noqa: E402

st.set_page_config(
    page_title="StaySync · Journey-to-Stay Live Engine",
    page_icon="🏨",
    layout="wide",
    initial_sidebar_state="collapsed",
)


@st.cache_resource
def get_store() -> StaySyncStore:
    """Shared process-wide store so multiple connected browser tabs see live sync."""
    return StaySyncStore(db_path=os.environ["DB_PATH"])


STORE = get_store()

# Custom StaySync dark departure-board styling
st.markdown(
    """
<style>
  .block-container { padding-top: 1.2rem; padding-bottom: 2.5rem; max-width: 1240px; }
  .ss-header {
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 10px;
    border-bottom: 2px solid #ffb000; padding-bottom: 10px; margin-bottom: 14px;
  }
  .ss-title { font-family: ui-monospace, Consolas, monospace; font-size: 1.6rem;
              font-weight: 800; letter-spacing: 0.16em; color: #ffb000; margin: 0; }
  .ss-sub { color: #949ba8; font-size: 0.85rem; }
  .ss-pill {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
    border-radius: 99px; font-size: 0.72rem; font-weight: 700; letter-spacing: 0.08em;
    border: 1px solid #1f4d35; background: #0e1f16; color: #3ee589;
  }
  .ss-pill.warn { border-color: #634808; background: #221906; color: #ffb000; }
  .ss-pill.red { border-color: #63221d; background: #25100e; color: #ff5a4d; }
  .ss-pill.info { border-color: #1a475c; background: #0c1e27; color: #45caff; }
  .ss-flaps { display: flex; gap: 4px; flex-wrap: wrap; margin-top: 4px; }
  .ss-f {
    width: 32px; height: 46px; background: #050608; border: 1px solid #303540;
    border-radius: 5px; color: #ffb000; font: 700 26px/1 ui-monospace, Consolas, monospace;
    display: grid; place-items: center; position: relative;
  }
  .ss-f.red { color: #ff5a4d; border-color: #5b2320; }
  .ss-f.green { color: #3ee589; border-color: #1f4d35; }
  .ss-f.sp { width: 10px; border: 0; background: transparent; }
  .ss-card {
    background: #13161c; border: 1px solid #262b35; border-radius: 8px;
    padding: 12px 14px; margin-bottom: 10px;
  }
  .ss-ticket {
    background: #0f1217; border: 1px solid #262b35; border-left: 5px solid #3ee589;
    border-radius: 6px; padding: 10px 12px; margin-bottom: 8px;
  }
  .ss-ticket.warn { border-left-color: #ffb000; }
  .ss-ticket.high, .ss-ticket.critical { border-left-color: #ff5a4d; }
  .ss-tk { font: 700 0.72rem/1 ui-monospace, Consolas, monospace;
           letter-spacing: 0.1em; text-transform: uppercase; color: #3ee589; }
  .ss-ticket.warn .ss-tk { color: #ffb000; }
  .ss-ticket.high .ss-tk, .ss-ticket.critical .ss-tk { color: #ff5a4d; }
  .ss-pass {
    background: linear-gradient(135deg, #12241a, #0e151f);
    border: 1px solid #26593d; border-radius: 8px; padding: 14px;
  }
  .ss-pass-code {
    font: 700 1.35rem/1.2 ui-monospace, Consolas, monospace;
    color: #3ee589; letter-spacing: 0.08em; margin: 6px 0;
  }
  .ss-log {
    background: #0a0c10; border: 1px solid #262b35; border-radius: 6px;
    padding: 8px 10px; font: 0.78rem/1.55 ui-monospace, Consolas, monospace;
    max-height: 280px; overflow-y: auto;
  }
  .ss-room {
    background: #0f1217; border: 1px solid #262b35; border-radius: 6px;
    padding: 9px 10px; font-size: 0.8rem; margin-bottom: 4px;
  }
  .ss-room.ready { border-color: #1f4d35; }
  .ss-room.held, .ss-room.turndown_shifted { border-color: #634808; }
  .ss-room.resale_queued { border-color: #63221d; }
  .ss-room.extra_assigned { border-color: #1a475c; }
  .ss-room.released { border-style: dashed; opacity: 0.72; }
</style>
""",
    unsafe_allow_html=True,
)


def fmt_rs(n: int) -> str:
    return f"Rs {int(n):,}"


def flap_html(text: str, tone: str = "") -> str:
    cls = f"ss-f {tone}".strip()
    parts = [
        '<div class="ss-f sp"></div>' if ch == " " else f'<div class="{cls}">{ch}</div>'
        for ch in text
    ]
    return f'<div class="ss-flaps">{"".join(parts)}</div>'


def ticket_html(t: dict) -> str:
    sev = t["severity"]
    ack = t["ack_status"]
    ack_badge = (
        '<span class="ss-pill">CONFIRMED</span>'
        if ack == "done"
        else '<span class="ss-pill info">IN PROGRESS</span>'
        if ack == "in_progress"
        else '<span class="ss-pill warn">PENDING</span>'
    )
    sla = f"SLA: {t['sla_min']} min" if t["sla_min"] else "Continuous sync"
    meta = f" · Updated {t['ack_at']} by {t['ack_by']}" if t["ack_at"] else ""
    return (
        f'<div class="ss-ticket {sev}">'
        f'<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px">'
        f'<span class="ss-tk">{t["k"]} · {t["t"]}</span>{ack_badge}</div>'
        f'<div style="font-size:0.88rem;color:#eef0f4">{t["m"]}</div>'
        f'<div style="font-size:0.74rem;color:#949ba8;margin-top:5px">{sla}{meta}</div>'
        f"</div>"
    )


def log_html(logs: list[dict]) -> str:
    colors = {
        "TRAVEL": "#ffb000",
        "RAIL_API": "#ffb000",
        "FLIGHT_API": "#ffb000",
        "GROUP": "#ffb000",
        "HOTEL": "#3ee589",
        "WEATHER": "#45caff",
        "WEATHER_API": "#45caff",
        "OPEN-METEO": "#45caff",
        "SYNC": "#b794ff",
        "SYSTEM": "#b794ff",
        "SCENARIO": "#b794ff",
        "WEBHOOK": "#b794ff",
    }
    rows = []
    for entry in logs:
        c = colors.get(entry["src"], "#949ba8")
        rows.append(
            f'<div style="border-bottom:1px solid #181c23;padding:2px 0">'
            f'<span style="color:#666d7a">{entry["t"]}</span> '
            f'<span style="color:{c};font-weight:700">[{entry["src"]}]</span> '
            f'<span style="color:#eef0f4">{entry["msg"]}</span></div>'
        )
    return f'<div class="ss-log">{"".join(rows)}</div>'


def render_app() -> None:
    snap = STORE.snapshot()
    w = snap["weather"]
    risk_pct = round(snap["p"] * 100)
    st_map = {
        "on_time": ("ON TIME", ""),
        "delayed": ("DELAYED", "warn"),
        "diverted": ("DIVERTED", "red"),
        "cancelled": ("CANCELLED", "red"),
    }
    st_lbl, st_cls = st_map.get(snap["status"], ("SYNC", "info"))
    w_cls = "red" if w["severity"] >= 3 else "warn" if w["severity"] >= 1 else "info"

    st.markdown(
        f"""
        <div class="ss-header">
          <div>
            <div class="ss-title">STAYSYNC</div>
            <div class="ss-sub">Real-time Journey &harr; Hotel Operations Disruption Engine · Streamlit Cloud Edition</div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
            <span class="ss-pill {w_cls}">WEATHER: {w['label'].upper()} · {w['temp_c']}°C</span>
            <span class="ss-pill {st_cls}">{st_lbl}</span>
            <span class="ss-pill">● LIVE SYNC</span>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if snap["disrupted"]:
        default_note = f"{snap['mode'].title()} {snap['ref']} ({st_lbl})"
        st.error(
            f"**Disruption Active:** {snap['note'] or default_note} "
            f"— Hotel operations auto-synchronized (`{snap['last_source']}` · `{snap['updated_at']}`).",
            icon="🚨",
        )

    tab_bridge, tab_traveler, tab_hotel, tab_bus = st.tabs(
        ["Command Bridge", "Traveler & Group", "Hotel Operations", "Event Bus & API"]
    )

    # ── TAB 1: COMMAND BRIDGE ────────────────────────────────────────────────
    with tab_bridge:
        c1, c2, c3 = st.columns([1.2, 1.0, 1.3])
        eta_text = "CANCEL" if snap["status"] == "cancelled" else f"{snap['eta']}{' +1' if snap['nextday'] else ''}"
        eta_tone = "red" if snap["status"] == "cancelled" or snap["band"] >= 3 else "green" if snap["band"] == 0 else ""
        risk_tone = "red" if risk_pct >= 60 else "green" if risk_pct < 20 else ""

        with c1:
            st.caption("REVISED HOTEL CHECK-IN ETA")
            st.markdown(flap_html(eta_text, eta_tone), unsafe_allow_html=True)
            buf = f" · +{snap['weather_buffer']}m weather buffer" if snap["weather_buffer"] else ""
            st.caption(f"Scheduled: `{snap['scheduled_eta']}`{buf}")
        with c2:
            st.caption("NO-SHOW RISK")
            st.markdown(flap_html(f"{risk_pct}%", risk_tone), unsafe_allow_html=True)
            st.caption(f"Effective delay: `{snap['effective_delay']} min`")
        with c3:
            mode_icon = "✈️" if snap["mode"] == "flight" else "🚆"
            st.caption("ACTIVE JOURNEY")
            st.markdown(f"**{mode_icon} {snap['ref']}**")
            st.caption(f"{snap['origin']} → {snap['destination']} → {snap['hotel_name']}")
            st.caption(f"Group: **{snap['size']} guests** · Rooms needed: **{snap['rooms']}**")

        st.divider()
        sc_cols = st.columns(6)
        presets = [
            ("On Time", "on_time", "secondary"),
            ("Delay +2.5h + Rain", "delayed_train", "secondary"),
            ("Cancelled Flight", "cancelled_flight", "primary"),
            ("Storm (8→4)", "storm_shrink", "secondary"),
            ("Surge (8→12)", "peak_surge", "secondary"),
        ]
        for idx, (label, sid, kind) in enumerate(presets):
            if sc_cols[idx].button(label, key=f"sc_{sid}", type=kind, width="stretch"):
                STORE.run_scenario(sid)
                st.rerun()
        if sc_cols[5].button("Reset", key="sc_reset", width="stretch"):
            STORE.reset()
            st.rerun()

        ctrl1, ctrl2, ctrl3 = st.columns([2.2, 1.0, 0.8])
        with ctrl1:
            new_delay = st.slider(
                "Simulate delay (minutes)",
                min_value=0,
                max_value=360,
                step=5,
                value=min(360, int(snap["delay"])),
                key="bridge_delay_slider",
            )
        with ctrl2:
            new_size = st.number_input(
                "Group size",
                min_value=1,
                max_value=16,
                value=int(snap["size"]),
                step=1,
                key="bridge_group_input",
            )
        with ctrl3:
            st.write("")
            if st.button("Apply Live", type="primary", width="stretch"):
                if new_delay != min(360, int(snap["delay"])):
                    STORE.set_delay(new_delay)
                if new_size != int(snap["size"]):
                    STORE.set_group_size(int(new_size))
                st.rerun()

        # KPI Row
        k1, k2, k3, k4, k5 = st.columns(5)
        k1.metric("Replan Time", f"{snap['ss']} min" if snap["manual"] else "0 min", f"-{snap['manual'] - snap['ss']} min" if snap["manual"] else "On track")
        k2.metric("Revenue at Risk", fmt_rs(snap["risk"]))
        k3.metric("Total Value Protected", fmt_rs(snap["total_value_protected"]), f"+{fmt_rs(snap['food_saved'])} food")
        delta_txt = f"{snap['rooms_delta']:+d} vs plan" if snap["rooms_delta"] else "On plan (4)"
        k4.metric("Rooms Allocated", str(snap["rooms"]), delta_txt)
        k5.metric("Kitchen Covers", str(snap["kitchen"]["covers"]), snap["kitchen"]["service_mode"])

        left, right = st.columns(2)
        with left:
            st.subheader("Traveler Side · Group Replan")
            if not snap["alts"]:
                st.info("Journey is on schedule. No group replan required.")
            else:
                tot = max(1, snap["total_votes"])
                for a in snap["alts"]:
                    is_win = snap["win"] == a["id"]
                    badge = "🏆 WINNER" if is_win else f"Fit {a['fit']}"
                    st.markdown(
                        f'<div class="ss-card" style="border-color:{"#3ee589" if is_win else "#262b35"}">'
                        f'<div style="display:flex;justify-content:space-between;align-items:center">'
                        f'<b>{a["name"]}</b><span class="ss-pill {"" if is_win else "info"}">{badge}</span></div>'
                        f'<div style="color:#949ba8;font-size:0.84rem;margin:4px 0">{a["desc"]} · <b>{a["cost"]}</b></div>'
                        f'<div style="color:#949ba8;font-size:0.75rem">{a["votes"]} vote(s)</div></div>',
                        unsafe_allow_html=True,
                    )
                    st.progress(min(1.0, a["votes"] / tot) if snap["total_votes"] else 0.0)
                    if st.button(f"Vote: {a['id'].upper()}", key=f"bv_{a['id']}", width="stretch"):
                        STORE.cast_vote(a["id"], voter="Guest")
                        st.rerun()
                if st.button("Simulate Majority Group Vote", key="bridge_sim_vote", width="stretch"):
                    STORE.simulate_vote()
                    st.rerun()
                if snap["win"]:
                    st.success(f"Consensus locked: **{snap['win_name']}** — pushed to hotel automatically.")
                else:
                    st.caption(f"Votes: {snap['total_votes']} / {snap['majority_needed']} needed for majority.")

        with right:
            st.subheader(f"Hotel Side · Auto-Dispatched ({len(snap['actions'])})")
            for t in snap["actions"]:
                st.markdown(ticket_html(t), unsafe_allow_html=True)

        st.subheader("Real-Time Event Bus")
        st.markdown(log_html(snap["log"]), unsafe_allow_html=True)

    # ── TAB 2: TRAVELER & GROUP ──────────────────────────────────────────────
    with tab_traveler:
        tc1, tc2 = st.columns(2)
        with tc1:
            st.subheader("Journey Leg & Weather Controls")
            with st.form("journey_form"):
                f1, f2 = st.columns(2)
                mode = f1.selectbox("Mode", ["train", "flight"], index=0 if snap["mode"] == "train" else 1)
                status = f2.selectbox(
                    "Status",
                    ["on_time", "delayed", "diverted", "cancelled"],
                    index=["on_time", "delayed", "diverted", "cancelled"].index(snap["status"]),
                )
                ref = st.text_input("Train / Flight Number", value=snap["ref"])
                f3, f4 = st.columns(2)
                delay_m = f3.number_input("Delay (minutes)", min_value=0, max_value=720, value=int(snap["delay"]), step=5)
                city = f4.text_input("Weather City", value=snap["city"])
                note = st.text_input("Disruption Note (optional)", value=snap["note"])
                submitted = st.form_submit_button("Push Journey Update to Hotel", type="primary", width="stretch")
                if submitted:
                    STORE.apply_disruption(
                        {
                            "mode": mode,
                            "status": status,
                            "ref": ref,
                            "minutes": int(delay_m),
                            "city": city,
                            "note": note,
                            "source": "FLIGHT_API" if mode == "flight" else "RAIL_API",
                        }
                    )
                    st.rerun()

            st.caption("Quick Weather Alerts")
            wc = st.columns(4)
            for idx, cond in enumerate(["clear", "rain", "fog", "storm"]):
                if wc[idx].button(cond.title(), key=f"wc_{cond}", width="stretch"):
                    STORE.set_weather(condition=cond)
                    st.rerun()
            if st.button("Fetch Live Weather (Open-Meteo)", width="stretch"):
                try:
                    live = fetch_live_weather(snap["city"])
                    STORE.set_weather(custom_weather=live, src="OPEN-METEO")
                    st.rerun()
                except Exception as exc:
                    st.warning(f"Live weather unavailable: {exc}")
            st.info(
                f"**{w.get('city', snap['city'])}:** {w['label']} · {w['temp_c']}°C · "
                f"Wind {w['wind_kmh']} km/h · Precip {w['precip_mm']} mm (`{w['source']}`)\n\n{w['advisory']}"
            )

        with tc2:
            st.subheader("WhatsApp / SMS Digital Check-In Pass")
            dp = snap["digital_pass"]
            st.markdown(
                f"""
                <div class="ss-pass">
                  <div style="display:flex;justify-content:space-between;align-items:center">
                    <span class="ss-pill">DIGITAL CHECK-IN PASS</span>
                    <span style="font-family:ui-monospace,Consolas,monospace;font-size:0.8rem;color:#949ba8">{snap['booking_ref']}</span>
                  </div>
                  <div class="ss-pass-code">{dp['code']}</div>
                  <div style="font-size:0.86rem;color:#eef0f4">
                    Smart Lock PIN: <b>{dp['pin']}</b> · Rooms: <b>{', '.join(dp['rooms'])}</b>
                  </div>
                  <div style="font-size:0.8rem;color:#949ba8;margin-top:4px">
                    Valid until: <b>{dp['valid_until']}</b> · WhatsApp Auto-Push: <b>{'READY' if dp['whatsapp_ready'] else 'Standby'}</b>
                  </div>
                </div>
                """,
                unsafe_allow_html=True,
            )

            st.subheader("Live Hotel Confirmations")
            actionable = [t for t in snap["actions"] if t["k"] != "SYNC"]
            if not actionable:
                st.caption("No active disruption tickets.")
            for t in actionable:
                lbl = "Confirmed by Hotel" if t["ack_status"] == "done" else "In Progress" if t["ack_status"] == "in_progress" else "Pending"
                st.write(f"- **{t['k']} · {t['t']}** — `{lbl}`")

            st.subheader("Cast Group Vote")
            voter = st.text_input("Voter name", value="Aarav", key="tv_voter")
            if snap["alts"]:
                for a in snap["alts"]:
                    if st.button(f"Vote '{a['name']}' ({a['votes']})", key=f"tv_{a['id']}", width="stretch"):
                        STORE.cast_vote(a["id"], voter=voter)
                        st.rerun()
            else:
                st.caption("No replan voting needed while on time.")

    # ── TAB 3: HOTEL OPERATIONS ──────────────────────────────────────────────
    with tab_hotel:
        st.subheader("Room Allocation Board")
        room_statuses = [
            "ready",
            "held",
            "turndown_shifted",
            "cleaning",
            "extra_assigned",
            "resale_queued",
            "released",
            "available",
        ]
        r_cols = st.columns(4)
        for idx, r in enumerate(snap["rooms_grid"]):
            with r_cols[idx % 4]:
                tag = "GROUP" if r["assigned"] else "FREE"
                st.markdown(
                    f'<div class="ss-room {r["status"]}">'
                    f'<div style="display:flex;justify-content:space-between"><b>RM {r["id"]}</b><span>{tag}</span></div>'
                    f'<div style="color:#949ba8">{r["type"]} · {r["housekeeper"]}</div>'
                    f"</div>",
                    unsafe_allow_html=True,
                )
                cur_idx = room_statuses.index(r["status"]) if r["status"] in room_statuses else 0
                chosen = st.selectbox(
                    f"Status RM {r['id']}",
                    room_statuses,
                    index=cur_idx,
                    key=f"rm_{r['id']}",
                    label_visibility="collapsed",
                )
                if chosen != r["status"]:
                    STORE.update_room(r["id"], chosen)
                    st.rerun()

        st.divider()
        hc1, hc2 = st.columns([1.25, 1])
        with hc1:
            st.subheader("Actionable Department Tickets")
            for t in snap["actions"]:
                st.markdown(ticket_html(t), unsafe_allow_html=True)
                if t["k"] != "SYNC":
                    b1, b2 = st.columns(2)
                    if t["ack_status"] not in ("in_progress", "done"):
                        if b1.button(f"Start · {t['id']}", key=f"start_{t['id']}", width="stretch"):
                            STORE.ack_ticket(t["id"], "in_progress", by="Ops Desk")
                            st.rerun()
                    if t["ack_status"] != "done":
                        if b2.button(f"Complete · {t['id']}", key=f"done_{t['id']}", type="primary", width="stretch"):
                            STORE.ack_ticket(t["id"], "done", by="Ops Desk")
                            st.rerun()
        with hc2:
            st.subheader("Kitchen & Food Service")
            ko = snap["kitchen"]
            st.markdown(
                f"- **Mode:** {ko['service_mode']}\n"
                f"- **Covers:** `{ko['covers']}`\n"
                f"- **Prep Window:** `{ko['prep_window']}`\n"
                f"- **Food Waste Saved:** `{fmt_rs(ko['food_waste_saved_rs'])}`"
            )

            st.subheader("Staffing & Roster")
            sf = snap["staffing"]
            st.markdown(
                f"- **Front Desk:** `{sf['front_desk']}` · **Housekeeping:** `{sf['housekeeping']}`\n"
                f"- **Kitchen:** `{sf['kitchen']}` · **Overtime:** `+{sf['overtime_hours']}h`\n"
                f"- {sf['roster_note']}"
            )

            st.subheader("Inventory & Amenities")
            inv = snap["inventory"]
            st.markdown(
                f"- **Linen Packs:** `{inv['linen_packs_needed']}` · **Amenity Kits:** `{inv['amenity_kits_needed']}`\n"
                f"- **Umbrellas Staged:** `{inv['umbrellas_staged']}` · **Late Meal Boxes:** `{inv['late_meal_boxes']}`\n"
                f"- **Rooms Freed:** `{inv['rooms_freed']}` · **Rooms Extra:** `{inv['rooms_extra']}`"
            )

        st.subheader("Housekeeping Schedule")
        st.dataframe(snap["housekeeping"], width="stretch", hide_index=True)

    # ── TAB 4: EVENT BUS & API ───────────────────────────────────────────────
    with tab_bus:
        st.subheader("Full Chronological Event Bus")
        st.markdown(log_html(snap["log"]), unsafe_allow_html=True)

        st.subheader("External Webhook API (Self-Hosted / Render / Railway / Fly)")
        st.code(
            'curl -X POST https://your-staysync-api/api/disruption \\\n'
            '  -H "Content-Type: application/json" \\\n'
            '  -d \'{"mode":"flight","ref":"AI-865","status":"cancelled","weather":"fog","minutes":480,"size":8}\'',
            language="bash",
        )
        with st.expander("Inspect Live State JSON"):
            st.code(json.dumps(snap, indent=2), language="json")


render_app()
