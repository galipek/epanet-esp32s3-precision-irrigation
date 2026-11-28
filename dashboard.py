import asyncio
import csv
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import random
from datetime import datetime

import pymysql
import websockets
from nicegui import app, ui
from epanet_engine import HydraulicSimulator

# ==========================================
# KONFIGURASI MYSQL & LOGGING 24/7
# ==========================================
MYSQL_CONFIG = {
    "host": "127.0.0.1",
    "port": 3306,
    "user": "root",
    "password": "",              # Isi password MySQL Anda jika ada
    "database": "smart_irrigation",
    "charset": "utf8mb4",
}

LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.log")
logger = logging.getLogger("irrigation_dashboard")
logger.setLevel(logging.INFO)
handler = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(handler)

# ==========================================
# STATE GLOBAL APLIKASI
# ==========================================
state = {
    "sim_result": None,
    "setpoint": 3.0,
    "kp": 180.0,
    "ki": 60.0,
    "kd": 2.0,
    "auto_schedule": True,
    "s1h": 7,
    "s1m": 0,
    "s2h": 17,
    "s2m": 0,
    "rtc_time": "--:--:--",
    "pump_active": False,
    "virtual_mode": True,
    "esp_ip": "192.168.1.50",
    "ws_conn": None,
    "ws_connected": False,
    "db_connected": False,
    "esp_status": "STANDBY",
    "cur_p": 0.0,
    "cur_q": 0.0,
    "cur_vol": 0.0,
    "cur_pwm": 0.0,
    "integral": 0.0,
    "prev_err": 0.0,
    "fault_mode": "Normal",
    "timestamps": [],
    "p_hist": [],
    "sp_hist": [],
    "q_hist": [],
    "pwm_hist": [],
    "db_buffer": [],
}

BENCHMARK_ROWS = [
    {"nozzle": 1, "eff": "70 ± 1.15%", "hf": 0.20, "cu": "78%", "du": "68%", "ket": "Tekanan berlebih lokal"},
    {"nozzle": 2, "eff": "82 ± 1.05%", "hf": "-",  "cu": "86%", "du": "80%", "ket": "Overlap belum optimal"},
    {"nozzle": 3, "eff": "92 ± 0.56%", "hf": 0.58, "cu": "93%", "du": "88%", "ket": "Optimum (3.0 bar, 2.9 L/min)"},
    {"nozzle": 4, "eff": "86 ± 1.01%", "hf": "-",  "cu": "-",   "du": "-",   "ket": "Mulai terjadi pressure drop"},
    {"nozzle": 5, "eff": "78 ± 1.35%", "hf": 1.00, "cu": "80%", "du": "72%", "ket": "Head loss tinggi"},
]


def init_mysql_db() -> bool:
    try:
        conn = pymysql.connect(
            host=MYSQL_CONFIG["host"],
            port=MYSQL_CONFIG["port"],
            user=MYSQL_CONFIG["user"],
            password=MYSQL_CONFIG["password"],
            charset=MYSQL_CONFIG["charset"],
            connect_timeout=5,
        )
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{MYSQL_CONFIG['database']}`")
            cur.execute(f"USE `{MYSQL_CONFIG['database']}`")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS telemetry_logs (
                    id BIGINT AUTO_INCREMENT PRIMARY KEY,
                    recorded_at DATETIME NOT NULL,
                    mode VARCHAR(16) NOT NULL,
                    setpoint_bar FLOAT NOT NULL,
                    pressure_bar FLOAT NOT NULL,
                    flow_lpm FLOAT NOT NULL,
                    volume_l FLOAT NOT NULL,
                    pwm_pct FLOAT NOT NULL,
                    status_msg VARCHAR(32) NOT NULL,
                    INDEX idx_recorded_at (recorded_at)
                ) ENGINE=InnoDB
            """)
        conn.commit()
        conn.close()
        state["db_connected"] = True
        logger.info("MySQL siap: database '%s' aktif.", MYSQL_CONFIG["database"])
        return True
    except Exception as ex:
        state["db_connected"] = False
        logger.error("Gagal inisialisasi MySQL: %s", ex)
        return False


def insert_batch_mysql(rows: list) -> bool:
    if not rows:
        return True
    try:
        conn = pymysql.connect(**MYSQL_CONFIG, connect_timeout=5)
        with conn.cursor() as cur:
            sql = """
                INSERT INTO telemetry_logs
                (recorded_at, mode, setpoint_bar, pressure_bar, flow_lpm, volume_l, pwm_pct, status_msg)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """
            cur.executemany(sql, rows)
        conn.commit()
        conn.close()
        state["db_connected"] = True
        return True
    except Exception as ex:
        state["db_connected"] = False
        logger.error("Gagal insert ke MySQL: %s", ex)
        return False


def fetch_logs_mysql(limit: int = 5000) -> list:
    conn = pymysql.connect(**MYSQL_CONFIG, connect_timeout=5)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT recorded_at, mode, setpoint_bar, pressure_bar, flow_lpm, volume_l, pwm_pct, status_msg
            FROM telemetry_logs
            ORDER BY id DESC
            LIMIT %s
            """,
            (limit,),
        )
        rows = cur.fetchall()
    conn.close()
    return list(reversed(rows))


async def db_flush_loop():
    await asyncio.to_thread(init_mysql_db)
    while True:
        await asyncio.sleep(5.0)
        if not state["db_connected"]:
            await asyncio.to_thread(init_mysql_db)
        if state["db_buffer"]:
            batch = state["db_buffer"][:]
            state["db_buffer"].clear()
            ok = await asyncio.to_thread(insert_batch_mysql, batch)
            if not ok:
                state["db_buffer"] = (batch + state["db_buffer"])[-500:]


async def send_ws_command(payload: dict):
    if state["virtual_mode"]:
        return
    ws = state["ws_conn"]
    if ws is not None and state["ws_connected"]:
        try:
            await ws.send(json.dumps(payload))
        except Exception as ex:
            logger.warning("Gagal kirim WebSocket: %s", ex)
            ui.notify(f"Gagal mengirim ke ESP32-S3: {ex}", type="negative")
    else:
        ui.notify("ESP32-S3 belum terhubung via WebSocket!", type="warning")


async def ws_client_loop():
    while True:
        if state["virtual_mode"]:
            state["ws_connected"] = False
            state["ws_conn"] = None
            await asyncio.sleep(0.5)
            continue

        uri = f"ws://{state['esp_ip'].strip()}:81"
        try:
            async with websockets.connect(uri, ping_interval=5, ping_timeout=5) as ws:
                state["ws_conn"] = ws
                state["ws_connected"] = True
                logger.info("Terhubung ke ESP32-S3 di %s", uri)
                async for message in ws:
                    if state["virtual_mode"]:
                        break
                    try:
                        data = json.loads(message)
                        state["cur_p"] = float(data.get("p", 0.0))
                        state["cur_q"] = float(data.get("q", 0.0))
                        state["cur_vol"] = float(data.get("vol", 0.0))
                        state["cur_pwm"] = float(data.get("pwm", 0.0))
                        state["pump_active"] = bool(data.get("active", False))
                        state["esp_status"] = str(data.get("status", "UNKNOWN"))
                        if "sp" in data:
                            state["setpoint"] = float(data["sp"])
                        if "rtc" in data:
                            state["rtc_time"] = str(data["rtc"])
                        if "auto" in data:
                            state["auto_schedule"] = bool(data["auto"])
                    except json.JSONDecodeError:
                        pass
        except Exception:
            state["ws_connected"] = False
            state["ws_conn"] = None
            await asyncio.sleep(2.0)


def start_background_tasks():
    asyncio.create_task(db_flush_loop())
    asyncio.create_task(ws_client_loop())


app.on_startup(start_background_tasks)

ui.colors(primary="#0f766e", secondary="#0369a1", accent="#d97706")

with ui.header().classes("items-center justify-between bg-teal-800 text-white px-6 py-3 shadow-md"):
    with ui.row().classes("items-center gap-3"):
        ui.icon("water_drop", size="md")
        ui.label("Smart Micro-Irrigation Control & EPANET Studio").classes("text-lg font-bold")
    with ui.row().classes("items-center gap-2"):
        hdr_rtc_badge = ui.badge("RTC: --:--:--", color="sky-7").classes("text-xs font-mono font-semibold")
        hdr_db_badge = ui.badge("MYSQL: CHECKING", color="grey").classes("text-xs font-semibold")
        hdr_conn_badge = ui.badge("MODE VIRTUAL", color="amber-7").classes("text-xs font-semibold")

with ui.tabs().classes("w-full bg-slate-100 text-teal-900") as tabs:
    tab_sim = ui.tab("Simulasi Hidrolika (EPANET)", icon="science")
    tab_pid = ui.tab("Live Telemetry, PID & Jadwal RTC", icon="speed")
    tab_val = ui.tab("Validasi Benchmark", icon="fact_check")
    tab_ota = ui.tab("Firmware & Flasher", icon="memory")

with ui.tab_panels(tabs, value=tab_sim).classes("w-full p-4 bg-slate-50 min-h-screen"):

    with ui.tab_panel(tab_sim):
        with ui.row().classes("w-full gap-4 flex-wrap lg:flex-nowrap"):
            with ui.card().classes("w-full lg:w-1/3 p-5"):
                ui.label("Parameter Jaringan Pipa Lateral").classes("text-base font-bold text-teal-900 mb-2")
                in_nozzles = ui.number("Jumlah Nozzle Aktif", value=3, min=1, max=10, step=1).classes("w-full")
                in_pipe_id = ui.number("Diameter Dalam Pipa (mm)", value=8.0, min=4.0, max=25.0, step=0.5).classes("w-full")
                in_spacing = ui.number("Jarak Antar-Emitter (m)", value=1.0, min=0.2, max=5.0, step=0.1).classes("w-full")
                in_minor_k = ui.number("Koefisien Minor Loss (K)", value=2.2, min=0.0, max=10.0, step=0.1).classes("w-full")
                in_speed = ui.slider(min=0.5, max=1.0, step=0.05, value=1.0).classes("w-full mt-2")
                lbl_speed = ui.label("Kecepatan Pompa / Rasio PWM: 100%").classes("text-xs text-slate-600")
                in_speed.on_value_change(lambda e: lbl_speed.set_text(f"Kecepatan Pompa / Rasio PWM: {int(e.value * 100)}%"))

                with ui.row().classes("w-full gap-2 mt-4"):
                    btn_run_sim = ui.button("Jalankan EPANET", icon="play_arrow").classes("flex-1")
                    btn_send_sp = ui.button("Kirim ke PID", icon="send", color="amber-7").classes("flex-1")

            with ui.column().classes("w-full lg:w-2/3 gap-4"):
                with ui.grid(columns=3).classes("w-full gap-3"):
                    with ui.card().classes("p-3 border-l-4 border-teal-600"):
                        ui.label("Tekanan Pompa (Inlet)").classes("text-xs text-slate-500")
                        kpi_p = ui.label("- bar").classes("text-xl font-bold text-teal-800")
                    with ui.card().classes("p-3 border-l-4 border-sky-600"):
                        ui.label("Debit Total / Vol 5 Menit").classes("text-xs text-slate-500")
                        kpi_q = ui.label("- L/min").classes("text-xl font-bold text-sky-800")
                    with ui.card().classes("p-3 border-l-4 border-rose-600"):
                        ui.label("Head Loss (hf)").classes("text-xs text-slate-500")
                        kpi_hf = ui.label("- m").classes("text-xl font-bold text-rose-700")
                    with ui.card().classes("p-3 border-l-4 border-emerald-600"):
                        ui.label("Christiansen CU").classes("text-xs text-slate-500")
                        kpi_cu = ui.label("-%").classes("text-xl font-bold text-emerald-700")
                    with ui.card().classes("p-3 border-l-4 border-indigo-600"):
                        ui.label("Distribution Uniformity (DU)").classes("text-xs text-slate-500")
                        kpi_du = ui.label("-%").classes("text-xl font-bold text-indigo-700")
                    with ui.card().classes("p-3 border-l-4 border-amber-600"):
                        ui.label("File EPANET (.inp)").classes("text-xs text-slate-500")
                        kpi_inp = ui.label("-").classes("text-sm font-semibold text-amber-800 truncate")

                with ui.card().classes("w-full p-4"):
                    ui.label("Profil Tekanan & Debit per Nozzle").classes("text-sm font-bold text-slate-700 mb-2")
                    sim_chart = ui.echart({
                        "tooltip": {"trigger": "axis"},
                        "legend": {"data": ["Tekanan (bar)", "Debit (L/min)"]},
                        "xAxis": {"type": "category", "data": []},
                        "yAxis": [
                            {"type": "value", "name": "Tekanan (bar)"},
                            {"type": "value", "name": "Debit (L/min)"},
                        ],
                        "series": [
                            {"name": "Tekanan (bar)", "type": "bar", "data": [], "itemStyle": {"color": "#0f766e"}},
                            {"name": "Debit (L/min)", "type": "line", "yAxisIndex": 1, "data": [], "itemStyle": {"color": "#0369a1"}},
                        ],
                    }).classes("w-full h-72")

        def run_epanet_sim():
            try:
                n = int(in_nozzles.value)
                sim = HydraulicSimulator(
                    pipe_id_mm=float(in_pipe_id.value),
                    emitter_spacing_m=float(in_spacing.value),
                    minor_loss_k=float(in_minor_k.value),
                )
                res = sim.run(num_nozzles=n, pump_speed=float(in_speed.value), inp_filename=f"irigasi_{n}nozzle.inp")
                state["sim_result"] = res

                kpi_p.set_text(f"{res['inlet_pressure_bar']} bar")
                kpi_q.set_text(f"{res['total_flow_lpm']} L/min ({res['volume_5min_L']} L)")
                kpi_hf.set_text(f"{res['headloss_m']} m")
                kpi_cu.set_text(f"{res['cu_pct']}%")
                kpi_du.set_text(f"{res['du_pct']}%")
                kpi_inp.set_text(res["inp_file"])

                labels = [f"N{i}" for i in range(1, n + 1)]
                sim_chart.options["xAxis"]["data"] = labels
                sim_chart.options["series"][0]["data"] = res["nozzle_pressures_bar"]
                sim_chart.options["series"][1]["data"] = res["nozzle_flows_lpm"]
                sim_chart.update()
                ui.notify(f"Simulasi EPANET ({n} nozzle) selesai!", type="positive")
            except Exception as ex:
                logger.error("Error EPANET: %s", ex)
                ui.notify(f"Error EPANET: {ex}", type="negative")

        async def send_setpoint_to_pid():
            if not state["sim_result"]:
                ui.notify("Jalankan simulasi EPANET terlebih dahulu.", type="warning")
                return
            sp = state["sim_result"]["inlet_pressure_bar"]
            state["setpoint"] = sp
            in_sp.set_value(sp)
            if not state["virtual_mode"]:
                await send_ws_command({
                    "cmd": "set_pid",
                    "sp": state["setpoint"],
                    "kp": state["kp"],
                    "ki": state["ki"],
                    "kd": state["kd"],
                })
            ui.notify(f"Setpoint PID diperbarui ke {sp} bar", type="info")

        btn_run_sim.on_click(run_epanet_sim)
        btn_send_sp.on_click(send_setpoint_to_pid)

    with ui.tab_panel(tab_pid):
        with ui.row().classes("w-full gap-4 flex-wrap lg:flex-nowrap"):
            with ui.card().classes("w-full lg:w-1/3 p-5"):
                ui.label("Kendali Closed-Loop ESP32-S3").classes("text-base font-bold text-teal-900 mb-2")
                sw_virtual = ui.switch("Mode Simulasi Virtual (Tanpa Hardware)", value=True)
                in_ip = ui.input("IP WebSocket ESP32-S3", value=state["esp_ip"]).classes("w-full")

                ui.separator().classes("my-3")
                in_sp = ui.number("Setpoint Tekanan (bar)", value=3.0, min=0.5, max=6.0, step=0.1).classes("w-full")
                in_kp = ui.number("Kp (Proportional)", value=180.0, min=0.0, max=500.0, step=5.0).classes("w-full")
                in_ki = ui.number("Ki (Integral)", value=60.0, min=0.0, max=200.0, step=2.0).classes("w-full")
                in_kd = ui.number("Kd (Derivative)", value=2.0, min=0.0, max=50.0, step=0.5).classes("w-full")

                btn_apply_pid = ui.button("Terapkan PID ke ESP32-S3", icon="tune", color="primary").classes("w-full mt-2")

                sel_fault = ui.select(
                    ["Normal", "Tersumbat", "Bocor"],
                    value="Normal",
                    label="Uji Gangguan Hidrolika (Khusus Mode Virtual)",
                ).classes("w-full mt-2")

                def sync_local_state():
                    state["virtual_mode"] = sw_virtual.value
                    state["esp_ip"] = in_ip.value
                    state["setpoint"] = float(in_sp.value or 3.0)
                    state["kp"] = float(in_kp.value or 0.0)
                    state["ki"] = float(in_ki.value or 0.0)
                    state["kd"] = float(in_kd.value or 0.0)
                    state["fault_mode"] = sel_fault.value

                for ctrl in (sw_virtual, in_ip, in_sp, in_kp, in_ki, in_kd, sel_fault):
                    ctrl.on_value_change(lambda _: sync_local_state())

                async def apply_pid_to_esp():
                    sync_local_state()
                    if state["virtual_mode"]:
                        ui.notify("Parameter PID diterapkan di Mode Virtual.", type="info")
                    else:
                        await send_ws_command({
                            "cmd": "set_pid",
                            "sp": state["setpoint"],
                            "kp": state["kp"],
                            "ki": state["ki"],
                            "kd": state["kd"],
                        })
                        ui.notify("Parameter PID dikirim & disimpan di NVS ESP32-S3!", type="positive")

                btn_apply_pid.on_click(apply_pid_to_esp)

                with ui.row().classes("w-full gap-2 mt-4"):
                    btn_start = ui.button("Start Pompa", icon="power_settings_new", color="positive").classes("flex-1")
                    btn_stop = ui.button("Stop", icon="stop", color="negative").classes("flex-1")
                btn_export = ui.button("Ekspor Log MySQL ke CSV", icon="download", color="secondary").classes("w-full mt-2")

                async def toggle_pump(active: bool):
                    if state["virtual_mode"]:
                        state["pump_active"] = active
                        if active:
                            state["cur_vol"] = 0.0
                        else:
                            state["integral"] = 0.0
                            state["prev_err"] = 0.0
                        ui.notify("Pompa Virtual AKTIF" if active else "Pompa Virtual BERHENTI", type="positive" if active else "warning")
                    else:
                        await send_ws_command({"cmd": "start" if active else "stop"})
                        ui.notify("Perintah START dikirim ke ESP32-S3" if active else "Perintah STOP dikirim ke ESP32-S3", type="info")

                async def export_csv_from_mysql():
                    try:
                        rows = await asyncio.to_thread(fetch_logs_mysql, 5000)
                        if not rows:
                            ui.notify("Belum ada data tersimpan di MySQL.", type="warning")
                            return
                        buf = io.StringIO()
                        writer = csv.writer(buf)
                        writer.writerow(["Recorded_At", "Mode", "Setpoint_bar", "Pressure_bar", "Flow_Lmin", "Volume_L", "PWM_pct", "Status"])
                        writer.writerows(rows)
                        fname = f"irrigation_mysql_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
                        ui.download(buf.getvalue().encode("utf-8"), filename=fname)
                    except Exception as ex:
                        ui.notify(f"Gagal membaca MySQL: {ex}", type="negative")

                btn_start.on_click(lambda: toggle_pump(True))
                btn_stop.on_click(lambda: toggle_pump(False))
                btn_export.on_click(export_csv_from_mysql)

            with ui.column().classes("w-full lg:w-2/3 gap-4"):
                with ui.grid(columns=4).classes("w-full gap-3"):
                    with ui.card().classes("p-3"):
                        ui.label("Tekanan Aktual").classes("text-xs text-slate-500")
                        live_p = ui.label("0.00 bar").classes("text-xl font-bold text-teal-800")
                    with ui.card().classes("p-3"):
                        ui.label("Debit / Volume").classes("text-xs text-slate-500")
                        live_q = ui.label("0.00 L/min (0.0 L)").classes("text-lg font-bold text-sky-800")
                    with ui.card().classes("p-3"):
                        ui.label("Duty Cycle PWM").classes("text-xs text-slate-500")
                        live_pwm = ui.label("0 %").classes("text-xl font-bold text-amber-700")
                    with ui.card().classes("p-3"):
                        ui.label("Status Hidrolika").classes("text-xs text-slate-500")
                        live_status = ui.badge("STANDBY", color="grey").classes("mt-1 text-xs")

                with ui.card().classes("w-full p-4"):
                    ui.label("Grafik Real-Time: Tekanan, Setpoint, Debit, dan PWM").classes("text-sm font-bold text-slate-700 mb-2")
                    live_chart = ui.echart({
                        "animation": False,
                        "tooltip": {"trigger": "axis"},
                        "legend": {"data": ["Setpoint (bar)", "Tekanan (bar)", "Debit (L/min)", "PWM (%)"]},
                        "xAxis": {"type": "category", "data": []},
                        "yAxis": [
                            {"type": "value", "name": "bar / L/min", "min": 0, "max": 6},
                            {"type": "value", "name": "PWM (%)", "min": 0, "max": 100},
                        ],
                        "series": [
                            {"name": "Setpoint (bar)", "type": "line", "data": [], "lineStyle": {"type": "dashed", "color": "#64748b"}, "showSymbol": False},
                            {"name": "Tekanan (bar)", "type": "line", "data": [], "itemStyle": {"color": "#0f766e"}, "showSymbol": False},
                            {"name": "Debit (L/min)", "type": "line", "data": [], "itemStyle": {"color": "#0284c7"}, "showSymbol": False},
                            {"name": "PWM (%)", "type": "line", "yAxisIndex": 1, "data": [], "itemStyle": {"color": "#d97706"}, "showSymbol": False},
                        ],
                    }).classes("w-full h-72")

                with ui.card().classes("w-full p-4 border-t-4 border-sky-700"):
                    with ui.row().classes("w-full items-center justify-between mb-2"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("schedule", color="sky-7")
                            ui.label("Penjadwalan Otomatis RTC DS3231 (Otonom 24/7)").classes("text-sm font-bold text-teal-900")
                        lbl_rtc_panel = ui.label("Jam RTC: --:--:--").classes("text-sm font-mono font-bold text-sky-800")

                    with ui.row().classes("w-full items-end gap-3 flex-wrap"):
                        sw_auto_sched = ui.switch("Jadwal Aktif", value=state["auto_schedule"])
                        in_s1h = ui.number("Slot 1 Jam", value=state["s1h"], min=0, max=23, step=1).classes("w-24")
                        in_s1m = ui.number("Slot 1 Menit", value=state["s1m"], min=0, max=59, step=1).classes("w-24")
                        in_s2h = ui.number("Slot 2 Jam", value=state["s2h"], min=0, max=23, step=1).classes("w-24")
                        in_s2m = ui.number("Slot 2 Menit", value=state["s2m"], min=0, max=59, step=1).classes("w-24")
                        btn_save_sched = ui.button("Simpan Jadwal ke ESP32-S3", icon="save", color="secondary").classes("h-10")

                    async def save_schedule_to_esp():
                        state["auto_schedule"] = bool(sw_auto_sched.value)
                        state["s1h"] = int(max(0, min(23, in_s1h.value or 0)))
                        state["s1m"] = int(max(0, min(59, in_s1m.value or 0)))
                        state["s2h"] = int(max(0, min(23, in_s2h.value or 0)))
                        state["s2m"] = int(max(0, min(59, in_s2m.value or 0)))

                        sched_str = f"{state['s1h']:02d}:{state['s1m']:02d} & {state['s2h']:02d}:{state['s2m']:02d}"
                        if state["virtual_mode"]:
                            ui.notify(f"Jadwal tersimpan di Mode Virtual ({sched_str}).", type="info")
                        else:
                            await send_ws_command({
                                "cmd": "set_schedule",
                                "auto": state["auto_schedule"],
                                "s1h": state["s1h"],
                                "s1m": state["s1m"],
                                "s2h": state["s2h"],
                                "s2m": state["s2m"],
                            })
                            ui.notify(f"Jadwal RTC ({sched_str}) dikirim & disimpan di NVS ESP32-S3!", type="positive")

                    btn_save_sched.on_click(save_schedule_to_esp)

        def telemetry_tick():
            now_dt = datetime.now()
            now_str = now_dt.strftime("%H:%M:%S")
            dt = 0.5

            rtc_display = now_str if state["virtual_mode"] else (state["rtc_time"] if state["ws_connected"] else "--:--:--")
            hdr_rtc_badge.set_text(f"RTC: {rtc_display}")
            lbl_rtc_panel.set_text(f"Jam RTC: {rtc_display}")

            hdr_db_badge.set_text("MYSQL: AKTIF" if state["db_connected"] else "MYSQL: OFFLINE")
            hdr_db_badge.props(f"color={'positive' if state['db_connected'] else 'negative'}")

            if state["virtual_mode"]:
                hdr_conn_badge.set_text("MODE VIRTUAL")
                hdr_conn_badge.props("color=amber-7")
            elif state["ws_connected"]:
                hdr_conn_badge.set_text(f"ESP32-S3 TERHUBUNG ({state['esp_ip']})")
                hdr_conn_badge.props("color=positive")
            else:
                hdr_conn_badge.set_text(f"MENGHUBUNGKAN KE {state['esp_ip']}...")
                hdr_conn_badge.props("color=negative")

            if state["virtual_mode"]:
                if state["pump_active"]:
                    err = state["setpoint"] - state["cur_p"]
                    state["integral"] = max(-20.0, min(20.0, state["integral"] + err * dt))
                    deriv = (err - state["prev_err"]) / dt
                    state["prev_err"] = err

                    pwm_10bit = (state["kp"] * err) + (state["ki"] * state["integral"]) + (state["kd"] * deriv)
                    state["cur_pwm"] = max(35.0, min(100.0, (pwm_10bit / 1023.0) * 100.0))

                    gain_p = 0.045 if state["fault_mode"] == "Normal" else (0.062 if state["fault_mode"] == "Tersumbat" else 0.022)
                    target_p = state["cur_pwm"] * gain_p
                    state["cur_p"] += (target_p - state["cur_p"]) * 0.45 + random.uniform(-0.03, 0.03)
                    state["cur_p"] = max(0.0, state["cur_p"])

                    if state["fault_mode"] == "Normal":
                        state["cur_q"] = max(0.0, 1.67 * (state["cur_p"] ** 0.5) + random.uniform(-0.04, 0.04))
                    elif state["fault_mode"] == "Tersumbat":
                        state["cur_q"] = max(0.0, 0.65 * (state["cur_p"] ** 0.5) + random.uniform(-0.03, 0.03))
                    else:
                        state["cur_q"] = max(0.0, 2.75 * (state["cur_p"] ** 0.5) + random.uniform(-0.05, 0.05))

                    state["cur_vol"] += state["cur_q"] * (dt / 60.0)
                else:
                    state["cur_pwm"] = 0.0
                    state["cur_p"] *= 0.4
                    state["cur_q"] *= 0.4

                if not state["pump_active"]:
                    status_txt, status_col = "STANDBY", "grey"
                elif state["cur_p"] >= 2.5 and state["cur_q"] < 1.5:
                    status_txt, status_col = "ALERT_CLOGGED", "negative"
                elif state["cur_pwm"] >= 95 and state["cur_p"] < 1.8 and state["cur_q"] > 3.2:
                    status_txt, status_col = "ALERT_LEAK", "warning"
                else:
                    status_txt, status_col = "OPTIMAL", "positive"
            else:
                status_txt = state["esp_status"] if state["ws_connected"] else "DISCONNECTED"
                if status_txt == "OPTIMAL":
                    status_col = "positive"
                elif status_txt.startswith("FAULT") or status_txt == "DISCONNECTED":
                    status_col = "negative"
                elif status_txt.startswith("WARN"):
                    status_col = "warning"
                else:
                    status_col = "grey"

            live_status.set_text(status_txt)
            live_status.props(f"color={status_col}")
            live_p.set_text(f"{state['cur_p']:.2f} bar")
            live_q.set_text(f"{state['cur_q']:.2f} L/min ({state['cur_vol']:.2f} L)")
            live_pwm.set_text(f"{state['cur_pwm']:.0f} %")

            if state["pump_active"]:
                mode_label = "VIRTUAL" if state["virtual_mode"] else "ESP32_S3"
                state["db_buffer"].append((
                    now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    mode_label,
                    round(state["setpoint"], 3),
                    round(state["cur_p"], 3),
                    round(state["cur_q"], 3),
                    round(state["cur_vol"], 3),
                    round(state["cur_pwm"], 1),
                    status_txt[:32],
                ))

            state["timestamps"].append(now_str)
            state["sp_hist"].append(round(state["setpoint"], 2))
            state["p_hist"].append(round(state["cur_p"], 2))
            state["q_hist"].append(round(state["cur_q"], 2))
            state["pwm_hist"].append(round(state["cur_pwm"], 1))

            if len(state["timestamps"]) > 50:
                for key in ("timestamps", "sp_hist", "p_hist", "q_hist", "pwm_hist"):
                    state[key].pop(0)

            live_chart.options["xAxis"]["data"] = state["timestamps"]
            live_chart.options["series"][0]["data"] = state["sp_hist"]
            live_chart.options["series"][1]["data"] = state["p_hist"]
            live_chart.options["series"][2]["data"] = state["q_hist"]
            live_chart.options["series"][3]["data"] = state["pwm_hist"]
            live_chart.update()

        ui.timer(0.5, telemetry_tick)

    with ui.tab_panel(tab_val):
        with ui.card().classes("w-full p-5"):
            ui.label("Acuan Data Eksperimen Laboratorium (1–5 Nozzle)").classes("text-base font-bold text-teal-900 mb-1")
            ui.label("Target optimum: 3 Nozzle | 3.0 bar | 2.9 L/min | 14.5 L per 5 menit (13.34 L efektif, 8% rugi distribusi)").classes("text-xs text-slate-600 mb-4")
            ui.table(
                columns=[
                    {"name": "nozzle", "label": "Jumlah Nozzle", "field": "nozzle", "align": "center"},
                    {"name": "eff", "label": "Efisiensi (η)", "field": "eff", "align": "center"},
                    {"name": "hf", "label": "Head Loss (m)", "field": "hf", "align": "center"},
                    {"name": "cu", "label": "CU", "field": "cu", "align": "center"},
                    {"name": "du", "label": "DU", "field": "du", "align": "center"},
                    {"name": "ket", "label": "Karakteristik", "field": "ket", "align": "left"},
                ],
                rows=BENCHMARK_ROWS,
            ).classes("w-full")

    with ui.tab_panel(tab_ota):
        with ui.card().classes("w-full p-5"):
            ui.label("PlatformIO Core CLI Flasher (ESP32-S3)").classes("text-base font-bold text-teal-900 mb-2")
            with ui.row().classes("w-full gap-3 items-end"):
                in_proj_dir = ui.input("Folder Proyek PlatformIO", value=os.path.join(os.path.dirname(os.path.abspath(__file__)), "firmware")).classes("flex-1")
                in_port = ui.input("Port COM atau IP OTA", value="COM3").classes("w-48")
                btn_flash = ui.button("Compile & Upload", icon="upload").classes("h-10")

            pio_log = ui.log(max_lines=100).classes("w-full h-64 mt-4 bg-slate-900 text-emerald-300 font-mono text-xs p-3 rounded")

            async def run_pio_upload():
                pio_log.clear()
                pio_log.push(f"> Menjalankan: pio run -t upload --upload-port {in_port.value}")
                try:
                    proc = await asyncio.create_subprocess_exec(
                        "pio", "run", "-t", "upload", "--upload-port", in_port.value,
                        cwd=in_proj_dir.value,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    while True:
                        line = await proc.stdout.readline()
                        if not line:
                            break
                        pio_log.push(line.decode("utf-8", errors="ignore").rstrip())
                    await proc.wait()
                    pio_log.push(f"> Selesai dengan exit code: {proc.returncode}")
                except FileNotFoundError:
                    pio_log.push("[ERROR] PlatformIO CLI ('pio') belum terpasang atau belum masuk PATH.")
                except Exception as ex:
                    pio_log.push(f"[ERROR] {ex}")

            btn_flash.on_click(run_pio_upload)

ui.timer(0.2, run_epanet_sim, once=True)

ui.run(
    title="Smart Micro-Irrigation EPANET Studio",
    host="0.0.0.0",
    port=8080,
    show=False,
    reload=False,
)
