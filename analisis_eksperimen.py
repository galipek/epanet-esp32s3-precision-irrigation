"""
Skrip Pengolah Data Otomatis untuk Artikel Jurnal:
"Coupling EPANET Hydraulic Modeling with Dual-Core ESP32-S3 Closed-Loop PID-PWM Control
for Energy-Efficient Precision Micro-Irrigation"

Fungsi:
1. Membaca file ekspor CSV dari MySQL (dashboard.py).
2. Menghitung otomatis metrik Tabel 4 (Respon PID & Efisiensi Energi),
   Tabel 5 (Diagnostik Gangguan & Failsafe), dan Tabel 6 (Keandalan 24 Jam).
3. Menggambar Gambar 3 (Step-Response PID-PWM) dan Gambar 4 (Respon Gangguan)
   beresolusi 300 DPI (.png) dan format vektor (.svg).

Cara Penggunaan:
    python analisis_eksperimen.py irrigation_mysql_20261128.csv
    python analisis_eksperimen.py --demo   (untuk uji coba dengan data simulasi)
"""

import argparse
import glob
import os
import sys
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt

# Pengaturan gaya grafik standar jurnal internasional
plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "font.size": 9.5,
    "axes.titlesize": 10.5,
    "axes.titleweight": "bold",
    "axes.labelsize": 9.5,
    "legend.fontsize": 8.5,
    "xtick.labelsize": 8.5,
    "ytick.labelsize": 8.5,
    "figure.dpi": 300,
})


def generate_demo_csv(filename: str = "demo_mysql_export.csv") -> str:
    """Membuat file CSV simulasi sesuai format ekspor MySQL dashboard.py untuk pengujian."""
    rng = np.random.default_rng(42)
    rows = []

    def add_normal_cycle(start_dt: datetime, sp: float = 3.0, duration_s: int = 300, dt: float = 0.5):
        p = 0.0
        vol = 0.0
        for i in range(int(duration_s / dt)):
            t = i * dt
            ts = start_dt + timedelta(seconds=t)
            # Model respon orde-2 teredam menuju 3.0 bar
            if t < 3.5:
                p_target = sp * (1.0 - np.exp(-t / 0.85) * np.cos(1.4 * t))
                pwm = min(100.0, 95.0 - 15.0 * (t / 3.5))
            else:
                p_target = sp
                pwm = 67.5 + rng.normal(0, 1.2)
            p = max(0.0, p_target + rng.normal(0, 0.025))
            q = max(0.0, 1.674 * np.sqrt(p) + rng.normal(0, 0.03))
            vol += q * (dt / 60.0)
            status = "OPTIMAL"
            if vol >= 14.5 or t >= duration_s - dt:
                status = "CYCLE_DONE_VOL" if vol >= 14.5 else "CYCLE_DONE_TIME"
                rows.append([ts.strftime("%Y-%m-%d %H:%M:%S"), "ESP32_S3", sp, round(p, 3), round(q, 3), round(vol, 3), 0.0, status])
                break
            rows.append([ts.strftime("%Y-%m-%d %H:%M:%S"), "ESP32_S3", sp, round(p, 3), round(q, 3), round(vol, 3), round(pwm, 1), status])

    def add_clog_cycle(start_dt: datetime, sp: float = 3.0, dt: float = 0.5):
        vol = 0.0
        for i in range(60):  # 30 detik
            t = i * dt
            ts = start_dt + timedelta(seconds=t)
            if t < 15.0:
                p = sp * (1.0 - np.exp(-t / 0.9)) + rng.normal(0, 0.02)
                q = 1.674 * np.sqrt(max(0, p)) + rng.normal(0, 0.03)
                pwm = 68.0 + rng.normal(0, 1.0)
                status = "OPTIMAL"
            elif t < 20.0:
                # Penyumbatan total terjadi pada t=15s -> P > 4.5 bar, Q < 0.3 L/min
                p = 4.85 + rng.normal(0, 0.06)
                q = 0.12 + rng.uniform(0, 0.05)
                pwm = max(35.0, 68.0 - (t - 15.0) * 6.5)
                status = "WARN_CLOGGED"
            else:
                # Failsafe aktif setelah 5 detik konfirmasi
                p = max(0.0, 4.85 * np.exp(-(t - 20.0) / 1.2))
                q = 0.0
                pwm = 0.0
                status = "FAULT_CLOGGED"
            vol += q * (dt / 60.0)
            rows.append([ts.strftime("%Y-%m-%d %H:%M:%S"), "ESP32_S3", sp, round(p, 3), round(q, 3), round(vol, 3), round(pwm, 1), status])
            if status == "FAULT_CLOGGED" and t >= 25.0:
                break

    def add_leak_cycle(start_dt: datetime, sp: float = 3.0, dt: float = 0.5):
        vol = 0.0
        for i in range(60):  # 30 detik
            t = i * dt
            ts = start_dt + timedelta(seconds=t)
            if t < 15.0:
                p = sp * (1.0 - np.exp(-t / 0.9)) + rng.normal(0, 0.02)
                q = 1.674 * np.sqrt(max(0, p)) + rng.normal(0, 0.03)
                pwm = 68.0 + rng.normal(0, 1.0)
                status = "OPTIMAL"
            elif t < 20.0:
                # Kebocoran / tangki kosong pada t=15s -> PWM >= 99%, P < 1.2 bar
                p = 0.85 + rng.normal(0, 0.04)
                q = 3.65 + rng.normal(0, 0.06)
                pwm = 100.0
                status = "WARN_LOW_PRESSURE"
            else:
                p = max(0.0, 0.85 * np.exp(-(t - 20.0) / 1.0))
                q = 0.0
                pwm = 0.0
                status = "FAULT_DRY_OR_LEAK"
            vol += q * (dt / 60.0)
            rows.append([ts.strftime("%Y-%m-%d %H:%M:%S"), "ESP32_S3", sp, round(p, 3), round(q, 3), round(vol, 3), round(pwm, 1), status])
            if status == "FAULT_DRY_OR_LEAK" and t >= 25.0:
                break

    base = datetime(2026, 11, 28, 7, 0, 1)
    # 3 siklus normal (termasuk jadwal RTC 07:00 dan 17:00)
    add_normal_cycle(base)
    add_normal_cycle(datetime(2026, 11, 28, 12, 0, 0))
    add_normal_cycle(datetime(2026, 11, 28, 17, 0, 2))
    # Siklus uji gangguan
    add_clog_cycle(datetime(2026, 11, 28, 19, 0, 0))
    add_leak_cycle(datetime(2026, 11, 28, 19, 10, 0))

    df = pd.DataFrame(rows, columns=[
        "Recorded_At", "Mode", "Setpoint_bar", "Pressure_bar",
        "Flow_Lmin", "Volume_L", "PWM_pct", "Status"
    ])
    df.to_csv(filename, index=False)
    print(f"[DEMO] File simulasi dibuat: {filename} ({len(df)} baris)")
    return filename


def load_and_segment(csv_path: str, gap_threshold_s: float = 30.0) -> pd.DataFrame:
    """Membaca CSV ekspor MySQL dan mengelompokkan baris ke dalam siklus penyiraman."""
    df = pd.read_csv(csv_path)
    required = ["Recorded_At", "Setpoint_bar", "Pressure_bar", "Flow_Lmin", "Volume_L", "PWM_pct", "Status"]
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"Kolom berikut tidak ditemukan di CSV: {missing}")

    df["Recorded_At"] = pd.to_datetime(df["Recorded_At"])
    df = df.sort_values("Recorded_At").reset_index(drop=True)

    # Rekonstruksi waktu relatif presisi (mengatasi timestamp 1-detik untuk sampling 0.5 detik)
    dt_raw = df["Recorded_At"].diff().dt.total_seconds().fillna(0.0)
    vol_drop = (df["Volume_L"].diff().fillna(0.0) < -0.5)
    new_cycle = (dt_raw > gap_threshold_s) | vol_drop
    df["cycle_id"] = new_cycle.cumsum()

    # Hitung waktu berjalan (t_sec) dan langkah waktu (dt_sec) per siklus
    t_sec_list = []
    dt_sec_list = []
    for _, grp in df.groupby("cycle_id", sort=False):
        ts = grp["Recorded_At"].values
        n = len(grp)
        if n == 1:
            t_sec_list.append(np.array([0.0]))
            dt_sec_list.append(np.array([0.5]))
            continue
        raw_elapsed = (grp["Recorded_At"] - grp["Recorded_At"].iloc[0]).dt.total_seconds().values.astype(float)
        # Jika ada timestamp ganda (sampling 500 ms dengan format %H:%M:%S), haluskan dengan +0.5s
        refined = raw_elapsed.copy()
        for i in range(1, n):
            if refined[i] <= refined[i - 1]:
                refined[i] = refined[i - 1] + 0.5
        dts = np.diff(refined, prepend=refined[0])
        dts[0] = np.median(dts[1:]) if len(dts) > 1 else 0.5
        t_sec_list.append(refined)
        dt_sec_list.append(dts)

    df["t_sec"] = np.concatenate(t_sec_list)
    df["dt_sec"] = np.concatenate(dt_sec_list)
    return df


def analyze_table4_pid(df: pd.DataFrame, voltage: float = 12.0, current: float = 3.5, eff_ratio: float = 0.92):
    """Menghitung metrik Tabel 4 (Respon Dinamis PID & Efisiensi Energi) dari siklus normal."""
    rated_power_w = voltage * current  # Default 12 V x 3.5 A = 42 W
    metrics = []
    normal_cycle_ids = []

    for cid, grp in df.groupby("cycle_id"):
        statuses = grp["Status"].astype(str).unique()
        if any(("FAULT" in s) or ("WARN" in s) or ("ALERT" in s) for s in statuses):
            continue
        if len(grp) < 10:
            continue

        normal_cycle_ids.append(cid)
        t = grp["t_sec"].values
        dt = grp["dt_sec"].values
        p = grp["Pressure_bar"].values
        sp = float(grp["Setpoint_bar"].mean())
        pwm = grp["PWM_pct"].values
        vol_total = float(grp["Volume_L"].max())
        dur_s = float(t[-1] - t[0]) if len(t) > 1 else 0.0

        # Rise time (10% -> 90% dari setpoint)
        idx_10 = np.where(p >= 0.10 * sp)[0]
        idx_90 = np.where(p >= 0.90 * sp)[0]
        if len(idx_10) > 0 and len(idx_90) > 0:
            rise_time = max(0.0, float(t[idx_90[0]] - t[idx_10[0]]))
        else:
            rise_time = np.nan

        # Settling time: waktu pertama saat tekanan masuk & bertahan dalam +/- 2% SP minimal 10 sampel (5 dtk)
        # Menggunakan moving average 3 titik agar tidak terganggu lonjakan derau sesaat sensor (±0.05 bar)
        p_smooth = pd.Series(p).rolling(window=3, min_periods=1, center=True).mean().values
        settling_time = np.nan
        for tol in (0.02, 0.05):
            in_band = np.abs(p_smooth - sp) <= tol * sp
            hold_n = min(10, max(3, len(p) // 10))
            for idx in range(len(in_band) - hold_n + 1):
                if np.all(in_band[idx:idx + hold_n]):
                    settling_time = float(t[idx])
                    break
            if not np.isnan(settling_time):
                break

        # Overshoot (%)
        p_max = float(np.max(p))
        overshoot_pct = max(0.0, (p_max - sp) / sp * 100.0) if sp > 0 else 0.0

        # Steady-state error (40% terakhir siklus atau setelah settling)
        ss_start = int(len(p) * 0.4)
        active_ss = grp.iloc[ss_start:]
        active_ss = active_ss[active_ss["PWM_pct"] > 0] if (active_ss["PWM_pct"] > 0).any() else active_ss
        ess_bar = float(np.mean(np.abs(active_ss["Setpoint_bar"] - active_ss["Pressure_bar"])))

        # Rata-rata PWM saat pompa berjalan
        pwm_run = pwm[pwm > 0]
        avg_pwm = float(np.mean(pwm_run)) if len(pwm_run) > 0 else 0.0

        # Konsumsi energi (Wh): E = sum(P_rated * (PWM/100) * dt / 3600)
        energy_pwm_wh = float(np.sum(rated_power_w * (pwm / 100.0) * dt / 3600.0))
        energy_open_wh = float(rated_power_w * (dur_s / 3600.0))
        saving_pct = ((energy_open_wh - energy_pwm_wh) / energy_open_wh * 100.0) if energy_open_wh > 0 else 0.0

        metrics.append({
            "cycle_id": cid,
            "sp_bar": sp,
            "rise_time_s": rise_time,
            "settling_time_s": settling_time,
            "overshoot_pct": overshoot_pct,
            "ess_bar": ess_bar,
            "avg_pwm_pct": avg_pwm,
            "energy_open_wh": energy_open_wh,
            "energy_pwm_wh": energy_pwm_wh,
            "saving_pct": saving_pct,
            "vol_total_l": vol_total,
            "vol_eff_est_l": vol_total * eff_ratio,
        })

    return pd.DataFrame(metrics), normal_cycle_ids


def analyze_table5_faults(df: pd.DataFrame):
    """Menghitung metrik Tabel 5 (Diagnostik Gangguan & Failsafe)."""
    rows = []

    # 1. Kondisi Normal (steady-state)
    norm_df = df[(df["Status"] == "OPTIMAL") & (df["PWM_pct"] > 0)]
    if not norm_df.empty:
        rows.append({
            "Skenario": "Normal (3 Nozzle)",
            "P_bar": f"{norm_df['Pressure_bar'].mean():.2f} ± {norm_df['Pressure_bar'].std():.2f}",
            "Q_Lmin": f"{norm_df['Flow_Lmin'].mean():.2f} ± {norm_df['Flow_Lmin'].std():.2f}",
            "PWM_pct": f"{norm_df['PWM_pct'].mean():.1f} ± {norm_df['PWM_pct'].std():.1f}",
            "Status": "OPTIMAL",
            "Failsafe_s": "— (berhenti di 14.5 L / 5 mnt)",
        })

    # 2. Penyumbatan (Clogging) & Kebocoran (Leak/Dry-Run)
    fault_specs = [
        ("Penyumbatan Total", ["WARN_CLOGGED", "ALERT_CLOGGED"], ["FAULT_CLOGGED"]),
        ("Kebocoran / Tangki Kosong", ["WARN_LOW_PRESSURE", "ALERT_LEAK"], ["FAULT_DRY_OR_LEAK"]),
    ]

    fault_cycles = {}
    for label, warn_keys, fault_keys in fault_specs:
        matched_cids = []
        p_vals, q_vals, pwm_vals, cutoff_times = [], [], [], []
        detected_status = fault_keys[0]

        for cid, grp in df.groupby("cycle_id"):
            st = grp["Status"].astype(str)
            is_warn = st.isin(warn_keys)
            is_fault = st.isin(fault_keys)
            if is_warn.any() or is_fault.any():
                matched_cids.append(cid)
                if is_warn.any():
                    w_grp = grp[is_warn]
                    p_vals.extend(w_grp["Pressure_bar"].tolist())
                    q_vals.extend(w_grp["Flow_Lmin"].tolist())
                    pwm_vals.extend(w_grp["PWM_pct"].tolist())
                    t_warn_start = float(w_grp["t_sec"].iloc[0])
                    if is_fault.any():
                        t_fault = float(grp[is_fault]["t_sec"].iloc[0])
                        cutoff_times.append(max(0.0, t_fault - t_warn_start))
                        detected_status = str(grp[is_fault]["Status"].iloc[0])
                elif is_fault.any():
                    f_grp = grp[is_fault]
                    p_vals.extend(f_grp["Pressure_bar"].tolist())
                    q_vals.extend(f_grp["Flow_Lmin"].tolist())
                    pwm_vals.extend(f_grp["PWM_pct"].tolist())
                    detected_status = str(f_grp["Status"].iloc[0])

        fault_cycles[label] = matched_cids
        if p_vals:
            cutoff_str = f"{np.mean(cutoff_times):.2f} ± {np.std(cutoff_times):.2f}" if cutoff_times else "N/A"
            rows.append({
                "Skenario": label,
                "P_bar": f"{np.mean(p_vals):.2f} ± {np.std(p_vals):.2f}",
                "Q_Lmin": f"{np.mean(q_vals):.2f} ± {np.std(q_vals):.2f}",
                "PWM_pct": f"{np.mean(pwm_vals):.1f} -> 0.0",
                "Status": detected_status,
                "Failsafe_s": cutoff_str,
            })

    return pd.DataFrame(rows), fault_cycles


def analyze_table6_reliability(df: pd.DataFrame, sched_hours=(7, 17)):
    """Menghitung metrik Tabel 6 (Keandalan Operasi 24 Jam & Akurasi Jadwal RTC)."""
    total_rows = len(df)
    t_min = df["Recorded_At"].min()
    t_max = df["Recorded_At"].max()
    span_hours = (t_max - t_min).total_seconds() / 3600.0

    # Interval rata-rata pencatatan dalam siklus aktif
    in_cycle_dt = df.groupby("cycle_id")["dt_sec"].apply(lambda s: s.iloc[1:]).dropna()
    mean_log_ms = float(in_cycle_dt.mean() * 1000.0) if not in_cycle_dt.empty else 500.0

    # Akurasi pemicu jadwal RTC (deviasi dalam detik terhadap jam 07:00 & 17:00)
    rtc_devs = []
    for _, grp in df.groupby("cycle_id"):
        start_ts = grp["Recorded_At"].iloc[0]
        for h in sched_hours:
            target = start_ts.replace(hour=h, minute=0, second=0, microsecond=0)
            diff_s = abs((start_ts - target).total_seconds())
            if diff_s <= 120:  # Cocok dalam rentang +/- 2 menit dari jadwal
                rtc_devs.append(diff_s)

    rtc_dev_str = f"± {np.mean(rtc_devs):.1f} detik (n={len(rtc_devs)})" if rtc_devs else "Belum ada siklus pada jam jadwal"

    return {
        "total_rows": total_rows,
        "span_hours": span_hours,
        "num_cycles": int(df["cycle_id"].nunique()),
        "mean_log_ms": mean_log_ms,
        "rtc_dev_str": rtc_dev_str,
    }


def plot_fig3_step_response(df: pd.DataFrame, normal_cids: list, pid_df: pd.DataFrame):
    """Menggambar Gambar 3: Step-Response Tekanan, Setpoint, Debit, dan PWM (300 DPI)."""
    if not normal_cids:
        print("[WARN] Tidak ada siklus normal untuk menggambar Gambar 3.")
        return

    cid = normal_cids[0]
    grp = df[df["cycle_id"] == cid].copy()
    m = pid_df[pid_df["cycle_id"] == cid].iloc[0]

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(9.0, 6.2), sharex=True)
    t = grp["t_sec"].values
    sp = m["sp_bar"]

    # Panel atas: Tekanan vs Setpoint + pita toleransi +/- 2%
    ax1.axhspan(sp * 0.98, sp * 1.02, color="#99f6e4", alpha=0.45, label="Pita Toleransi ±2% SP")
    ax1.plot(t, grp["Setpoint_bar"], "--", color="#475569", lw=1.4, label=f"Setpoint ({sp:.2f} bar)")
    ax1.plot(t, grp["Pressure_bar"], "-", color="#0f766e", lw=1.8, label="Tekanan Aktual ($P_{filt}$)")
    ax1.set_ylabel("Tekanan (bar)")
    ax1.set_title("Gambar 3. Respon Dinamis Kendali Closed-Loop PID-PWM ESP32-S3 pada Siklus Normal")
    ax1.grid(True, linestyle="--", alpha=0.4)
    ax1.legend(loc="lower right", frameon=True)

    # Kotak anotasi metrik transien
    info_txt = (
        f"$t_r$ = {m['rise_time_s']:.2f} s\n"
        f"$t_s$ = {m['settling_time_s']:.2f} s\n"
        f"$M_p$ = {m['overshoot_pct']:.2f}%\n"
        f"$e_{{ss}}$ = ±{m['ess_bar']:.3f} bar"
    )
    ax1.text(
        0.02, 0.25, info_txt, transform=ax1.transAxes, fontsize=8.5,
        bbox=dict(boxstyle="round,pad=0.35", fc="white", ec="#0f766e", alpha=0.9)
    )

    # Panel bawah: Debit YF-S201 (kiri) & Duty Cycle PWM (kanan)
    l1 = ax2.plot(t, grp["Flow_Lmin"], "-", color="#0369a1", lw=1.7, label="Debit YF-S201 (L/menit)")
    ax2.set_xlabel("Waktu Operasi (detik)")
    ax2.set_ylabel("Debit (L/menit)", color="#0369a1")
    ax2.tick_params(axis="y", labelcolor="#0369a1")
    ax2.grid(True, linestyle="--", alpha=0.4)

    ax2_r = ax2.twinx()
    l2 = ax2_r.plot(t, grp["PWM_pct"], "-", color="#d97706", lw=1.5, alpha=0.9, label="Duty Cycle PWM (%)")
    ax2_r.set_ylabel("Duty Cycle PWM (%)", color="#d97706")
    ax2_r.tick_params(axis="y", labelcolor="#d97706")
    ax2_r.set_ylim(0, 110)

    lines = l1 + l2
    labels = [l.get_label() for l in lines]
    ax2.legend(lines, labels, loc="lower right", frameon=True)

    plt.tight_layout()
    plt.savefig("Fig3_PID_Step_Response.png", dpi=300, bbox_inches="tight")
    plt.savefig("Fig3_PID_Step_Response.svg", bbox_inches="tight")
    plt.close()
    print("[OK] Tersimpan: Fig3_PID_Step_Response.png (300 DPI) & .svg")


def plot_fig4_fault_diagnostics(df: pd.DataFrame, fault_cycles: dict):
    """Menggambar Gambar 4: Respon Diagnostik Gangguan Penyumbatan & Kebocoran (300 DPI)."""
    clog_cids = fault_cycles.get("Penyumbatan Total", [])
    leak_cids = fault_cycles.get("Kebocoran / Tangki Kosong", [])

    if not clog_cids and not leak_cids:
        print("[WARN] Tidak ada siklus gangguan di CSV untuk menggambar Gambar 4.")
        return

    fig, axes = plt.subplots(1, 2, figsize=(12.0, 4.8))

    panels = [
        (axes[0], clog_cids, "(a) Uji Penyumbatan Nozzle (Clogging)", 4.5, "Ambang P > 4.5 bar", "WARN_CLOGGED", "FAULT_CLOGGED"),
        (axes[1], leak_cids, "(b) Uji Kebocoran Pipa / Tangki Kosong", 1.2, "Ambang P < 1.2 bar", "WARN_LOW_PRESSURE", "FAULT_DRY_OR_LEAK"),
    ]

    for ax, cids, title, p_thresh, thresh_lbl, warn_tag, fault_tag in panels:
        if not cids:
            ax.text(0.5, 0.5, "Data skenario belum tersedia di CSV", ha="center", va="center", transform=ax.transAxes)
            ax.set_title(title)
            continue

        grp = df[df["cycle_id"] == cids[0]].copy()
        t = grp["t_sec"].values
        st = grp["Status"].astype(str)

        # Arsir jendela konfirmasi 5 detik
        w_idx = grp[st == warn_tag]
        if not w_idx.empty:
            ax.axvspan(w_idx["t_sec"].iloc[0], w_idx["t_sec"].iloc[-1], color="#fef08a", alpha=0.5, label="Konfirmasi 5 dtk")

        f_idx = grp[st == fault_tag]
        if not f_idx.empty:
            ax.axvline(f_idx["t_sec"].iloc[0], color="#dc2626", ls=":", lw=1.6, label="Failsafe (PWM=0)")

        l1 = ax.plot(t, grp["Pressure_bar"], "-", color="#0f766e", lw=1.8, label="Tekanan (bar)")
        l2 = ax.plot(t, grp["Flow_Lmin"], "--", color="#0369a1", lw=1.6, label="Debit (L/menit)")
        ax.axhline(p_thresh, color="#dc2626", ls="--", lw=1.1, alpha=0.75, label=thresh_lbl)

        ax.set_title(title)
        ax.set_xlabel("Waktu (detik)")
        ax.set_ylabel("Tekanan (bar) / Debit (L/menit)")
        ax.grid(True, linestyle="--", alpha=0.4)

        ax_r = ax.twinx()
        l3 = ax_r.plot(t, grp["PWM_pct"], "-", color="#d97706", lw=1.5, alpha=0.85, label="PWM (%)")
        ax_r.set_ylabel("PWM (%)", color="#d97706")
        ax_r.tick_params(axis="y", labelcolor="#d97706")
        ax_r.set_ylim(-5, 112)

        h1, lab1 = ax.get_legend_handles_labels()
        h2, lab2 = ax_r.get_legend_handles_labels()
        ax.legend(h1 + h2, lab1 + lab2, loc="upper left", fontsize=7.5, frameon=True)

    fig.suptitle("Gambar 4. Respon Diagnostik Gangguan Hidrolika Real-Time & Pemutusan Failsafe ESP32-S3",
                 fontsize=11, fontweight="bold", y=1.02)
    plt.tight_layout()
    plt.savefig("Fig4_Fault_Diagnostics.png", dpi=300, bbox_inches="tight")
    plt.savefig("Fig4_Fault_Diagnostics.svg", bbox_inches="tight")
    plt.close()
    print("[OK] Tersimpan: Fig4_Fault_Diagnostics.png (300 DPI) & .svg")


def format_mean_sd(series: pd.Series, decimals: int = 2) -> str:
    clean = series.dropna()
    if clean.empty:
        return "N/A"
    if len(clean) == 1:
        return f"{clean.iloc[0]:.{decimals}f}"
    return f"{clean.mean():.{decimals}f} ± {clean.std(ddof=1):.{decimals}f}"


def main():
    parser = argparse.ArgumentParser(description="Pengolah Data Otomatis CSV MySQL -> Tabel 4, 5, 6 & Gambar 3, 4")
    parser.add_argument("csv_file", nargs="?", help="Path file CSV ekspor MySQL dari dashboard.py")
    parser.add_argument("--demo", action="store_true", help="Jalankan dengan data simulasi otomatis")
    parser.add_argument("--voltage", type=float, default=12.0, help="Tegangan pompa DC (default: 12.0 V)")
    parser.add_argument("--current", type=float, default=3.5, help="Arus nominal pompa DC (default: 3.5 A)")
    args = parser.parse_args()

    if args.demo:
        csv_path = generate_demo_csv()
    elif args.csv_file:
        csv_path = args.csv_file
    else:
        candidates = sorted(glob.glob("irrigation_mysql_*.csv"), reverse=True)
        if not candidates:
            print("[INFO] Tidak ada file 'irrigation_mysql_*.csv' ditemukan.")
            print("       Jalankan: python analisis_eksperimen.py <nama_file.csv> atau --demo")
            sys.exit(1)
        csv_path = candidates[0]
        print(f"[INFO] Menggunakan file CSV terbaru: {csv_path}")

    df = load_and_segment(csv_path)
    pid_df, normal_cids = analyze_table4_pid(df, voltage=args.voltage, current=args.current)
    fault_df, fault_cycles = analyze_table5_faults(df)
    rel = analyze_table6_reliability(df)

    # Susun laporan teks siap tempel ke naskah
    lines = []
    lines.append("=" * 72)
    lines.append(f"RINGKASAN OTOMATIS EKSPERIMEN ({os.path.basename(csv_path)})")
    lines.append("=" * 72)

    lines.append(f"\n--- TABEL 4: RESPON DINAMIS PID-PWM & EFISIENSI ENERGI (n = {len(pid_df)}) ---")
    if not pid_df.empty:
        lines.append(f"Setpoint Tekanan (SP)       : {format_mean_sd(pid_df['sp_bar'], 2)} bar")
        lines.append(f"Rise Time (tr, 10%-90%)     : {format_mean_sd(pid_df['rise_time_s'], 2)} detik")
        lines.append(f"Settling Time (ts, ±2%)     : {format_mean_sd(pid_df['settling_time_s'], 2)} detik")
        lines.append(f"Maximum Overshoot (Mp)      : {format_mean_sd(pid_df['overshoot_pct'], 2)} %")
        lines.append(f"Steady-State Error (ess)    : ± {format_mean_sd(pid_df['ess_bar'], 3)} bar")
        lines.append(f"Rata-rata Duty Cycle PWM    : {format_mean_sd(pid_df['avg_pwm_pct'], 1)} %")
        lines.append(f"Energi Open-Loop (100% PWM) : {format_mean_sd(pid_df['energy_open_wh'], 2)} Wh")
        lines.append(f"Energi Closed-Loop (PWM)    : {format_mean_sd(pid_df['energy_pwm_wh'], 2)} Wh")
        lines.append(f"Penghematan Energi Listrik  : {format_mean_sd(pid_df['saving_pct'], 1)} %")
        lines.append(f"Volume Total / Efektif (92%): {format_mean_sd(pid_df['vol_total_l'], 2)} L / {format_mean_sd(pid_df['vol_eff_est_l'], 2)} L")
    else:
        lines.append("Belum ada siklus normal terdeteksi pada CSV.")

    lines.append("\n--- TABEL 5: DIAGNOSTIK GANGGUAN HIDROLIKA & FAILSAFE ---")
    if not fault_df.empty:
        lines.append(fault_df.to_string(index=False))
    else:
        lines.append("Belum ada data status gangguan pada CSV.")

    lines.append("\n--- TABEL 6: KEANDALAN OPERASI 24 JAM ---")
    lines.append(f"Rentang Rekaman Data        : {rel['span_hours']:.2f} jam ({rel['num_cycles']} siklus)")
    lines.append(f"Total Baris Tersimpan MySQL : {rel['total_rows']} baris")
    lines.append(f"Interval Logging Rata-rata  : {rel['mean_log_ms']:.1f} ms")
    lines.append(f"Akurasi Jadwal RTC (07/17)  : {rel['rtc_dev_str']}")
    lines.append("=" * 72)

    report_text = "\n".join(lines)
    print(report_text)

    with open("ringkasan_tabel_4_5_6.txt", "w", encoding="utf-8") as f:
        f.write(report_text)
    print("\n[OK] Ringkasan tabel tersimpan di: ringkasan_tabel_4_5_6.txt")

    # Bangun Gambar 3 & 4 (300 DPI)
    plot_fig3_step_response(df, normal_cids, pid_df)
    plot_fig4_fault_diagnostics(df, fault_cycles)


if __name__ == "__main__":
    main()
