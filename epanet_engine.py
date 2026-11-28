"""Mesin simulasi hidrolika EPANET 2.2 (WNTR) untuk jaringan pipa lateral irigasi mikro."""
import numpy as np
import wntr


class HydraulicSimulator:
    def __init__(self, pipe_id_mm: float = 8.0, emitter_spacing_m: float = 1.0, minor_loss_k: float = 2.2):
        self.pipe_id_m = pipe_id_mm / 1000.0
        self.spacing_m = emitter_spacing_m
        self.minor_loss_k = minor_loss_k

    def run(self, num_nozzles: int = 3, pump_speed: float = 1.0, inp_filename: str = "irigasi.inp") -> dict:
        wn = wntr.network.WaterNetworkModel()
        wn.options.hydraulic.headloss = "D-W"
        wn.options.hydraulic.emitter_exponent = 0.5
        wn.options.time.duration = 0

        wn.add_reservoir("R1", base_head=0.0, coordinates=(0, 0))
        wn.add_junction("J_IN", base_demand=0.0, elevation=0.0, coordinates=(1, 0))

        q_nom = (2.9 / 1000.0) / 60.0
        q_max = (4.0 / 1000.0) / 60.0
        wn.add_curve("PUMP_CURVE", "HEAD", [(0.0, 68.0), (q_nom, 31.0), (q_max, 0.0)])
        wn.add_pump("PUMP1", "R1", "J_IN", pump_type="HEAD", pump_parameter="PUMP_CURVE", speed=pump_speed)

        c_emitter = ((0.97 / 1000.0) / 60.0) / (30.6 ** 0.5)

        prev_node = "J_IN"
        nozzle_nodes = []
        for i in range(1, num_nozzles + 1):
            node_name = f"N{i}"
            wn.add_junction(node_name, base_demand=0.0, elevation=0.3, coordinates=(1 + i, 0))
            wn.get_node(node_name).emitter_coefficient = c_emitter
            wn.add_pipe(
                f"PIPE_{i}",
                prev_node,
                node_name,
                length=self.spacing_m,
                diameter=self.pipe_id_m,
                roughness=0.0015 / 1000.0,
                minor_loss=self.minor_loss_k,
            )
            nozzle_nodes.append(node_name)
            prev_node = node_name

        wntr.network.write_inpfile(wn, inp_filename)
        sim = wntr.sim.EpanetSimulator(wn)
        results = sim.run_sim()

        pressures_m = results.node["pressure"].iloc[0]
        demands_m3s = results.node["demand"].iloc[0]

        p_inlet_bar = max(0.0, float(pressures_m["J_IN"]) / 10.197)
        nozzle_p_bar = [round(max(0.0, float(pressures_m[n]) / 10.197), 2) for n in nozzle_nodes]
        nozzle_q_lpm = [round(max(0.0, float(demands_m3s[n]) * 60000.0), 2) for n in nozzle_nodes]

        total_q_lpm = round(sum(nozzle_q_lpm), 2)
        vol_5min = round(total_q_lpm * 5.0, 2)
        headloss_m = round(max(0.0, float(pressures_m["J_IN"]) - float(pressures_m[nozzle_nodes[-1]])), 2)

        q_arr = np.array(nozzle_q_lpm, dtype=float)
        if len(q_arr) > 1 and q_arr.mean() > 0:
            cu_pct = round(float(100.0 * (1.0 - np.mean(np.abs(q_arr - q_arr.mean())) / q_arr.mean())), 1)
            lq_count = max(1, len(q_arr) // 4)
            du_pct = round(float(100.0 * (np.sort(q_arr)[:lq_count].mean() / q_arr.mean())), 1)
        else:
            cu_pct, du_pct = 100.0, 100.0

        return {
            "inlet_pressure_bar": round(p_inlet_bar, 2),
            "total_flow_lpm": total_q_lpm,
            "volume_5min_L": vol_5min,
            "headloss_m": headloss_m,
            "cu_pct": cu_pct,
            "du_pct": du_pct,
            "nozzle_pressures_bar": nozzle_p_bar,
            "nozzle_flows_lpm": nozzle_q_lpm,
            "inp_file": inp_filename,
        }
