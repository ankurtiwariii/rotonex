from datetime import datetime, timezone
import csv
import io
from flask import Flask, Response, jsonify, render_template, request

app = Flask(__name__)

# Ephemeral per-instance state (suitable for demo/session telemetry on Vercel)
engine_state = {
    "ignition_on": True,
    "throttle": 15,
    "cooling_fan_mode": "AUTO",  # "AUTO" or "FORCE_ON"
    "rpm": 1120,
    "temp": 82.4,
    "rpm_warn": 4500,
    "rpm_critical": 6500,
    "temp_warn": 95.0,
    "temp_critical": 105.0,
    "temp_cold_limit": 55.0,
    "temp_safe_restart": 85.0,
    "updated_at": datetime.now(timezone.utc).isoformat(),
}

telemetry_log: list[dict] = []
MAX_LOG_ITEMS = 500


def evaluate_diagnostics(rpm: float, temp: float, ignition_on: bool) -> dict:
    """Server-side mirror of Rotonex cross-parameter diagnostics."""
    if temp >= engine_state["temp_critical"] and rpm >= engine_state["rpm_critical"]:
        return {
            "code": "CRIT_FAULT",
            "severity": "critical",
            "title": "CRITICAL FAULT: OVERHEAT & REDLINE BREACH",
        }
    if temp >= engine_state["temp_critical"]:
        return {
            "code": "OVERHEAT",
            "severity": "critical",
            "title": "CRITICAL OVERHEAT FAULT DETECTED",
        }
    if rpm >= engine_state["rpm_critical"]:
        return {
            "code": "REDLINE",
            "severity": "critical",
            "title": "CRITICAL OVER-SPEED (REDLINE) WARNING",
        }
    if not ignition_on and rpm < 100:
        if temp > engine_state["temp_safe_restart"]:
            return {
                "code": "COOLDOWN",
                "severity": "warning",
                "title": "THERMAL COOLDOWN LOCKOUT ACTIVE (>85.0°C)",
            }
        return {
            "code": "STANDBY",
            "severity": "info",
            "title": "ENGINE OFF / READY FOR IGNITION",
        }
    if temp < engine_state["temp_cold_limit"] and rpm > 3200:
        return {
            "code": "COLD_REV",
            "severity": "warning",
            "title": "COLD REVVING WARNING: HIGH RPM AT LOW COOLANT TEMP",
        }
    if rpm < 1500 and temp >= engine_state["temp_warn"]:
        return {
            "code": "HEAT_SOAK",
            "severity": "warning",
            "title": "HEAT SOAK ALERT: HIGH TEMP AT LOW RPM",
        }
    if temp >= engine_state["temp_warn"] or rpm >= engine_state["rpm_warn"]:
        return {
            "code": "WARNING",
            "severity": "warning",
            "title": "ELEVATED OPERATING LOAD WARNING",
        }
    if temp < engine_state["temp_cold_limit"]:
        return {
            "code": "WARM_UP",
            "severity": "info",
            "title": "ENGINE WARM-UP PHASE",
        }
    return {
        "code": "OPTIMAL",
        "severity": "ok",
        "title": "OPTIMAL THERMAL EQUILIBRIUM",
    }


def compute_summary() -> dict:
    if not telemetry_log:
        return {
            "count": 0,
            "peak_rpm": 0,
            "avg_rpm": 0,
            "peak_temp": 0.0,
            "avg_temp": 0.0,
        }

    rpms = [row["rpm"] for row in telemetry_log]
    temps = [row["temp"] for row in telemetry_log]
    return {
        "count": len(telemetry_log),
        "peak_rpm": max(rpms),
        "avg_rpm": round(sum(rpms) / len(rpms)),
        "peak_temp": round(max(temps), 1),
        "avg_temp": round(sum(temps) / len(temps), 1),
    }


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify({
        "status": "ok",
        "service": "rotonex-ic-telemetry",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })


@app.get("/api/telemetry")
def get_telemetry():
    limit = request.args.get("limit", default=100, type=int)
    limit = max(1, min(limit, MAX_LOG_ITEMS))
    return jsonify({
        "state": engine_state,
        "summary": compute_summary(),
        "samples": telemetry_log[-limit:],
    })


@app.post("/api/telemetry")
def post_telemetry():
    payload = request.get_json(silent=True) or {}

    try:
        rpm = int(round(float(payload.get("rpm", engine_state["rpm"]))))
        temp = round(float(payload.get("temp", engine_state["temp"])), 1)
        throttle = int(payload.get("throttle", engine_state["throttle"]))
        ignition_on = bool(payload.get("ignition_on", engine_state["ignition_on"]))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid numeric telemetry values"}), 400

    rpm = max(0, min(rpm, 8000))
    temp = max(20.0, min(temp, 140.0))
    throttle = max(0, min(throttle, 100))

    now_dt = datetime.now(timezone.utc)
    timestamp_str = payload.get("timestamp") or now_dt.strftime("%H:%M:%S")
    diag = evaluate_diagnostics(rpm, temp, ignition_on)

    engine_state.update({
        "rpm": rpm,
        "temp": temp,
        "throttle": throttle,
        "ignition_on": ignition_on,
        "updated_at": now_dt.isoformat(),
    })

    record = {
        "timestamp": timestamp_str,
        "ignition": "ON" if ignition_on else "OFF",
        "throttle": throttle,
        "rpm": rpm,
        "temp": temp,
        "status": diag["code"],
        "diagnostic_title": diag["title"],
    }
    telemetry_log.append(record)
    if len(telemetry_log) > MAX_LOG_ITEMS:
        del telemetry_log[0]

    return jsonify({
        "recorded": record,
        "diagnostic": diag,
        "summary": compute_summary(),
    }), 201


@app.post("/api/control")
def update_control():
    payload = request.get_json(silent=True) or {}

    if "ignition_on" in payload:
        engine_state["ignition_on"] = bool(payload["ignition_on"])
        if not engine_state["ignition_on"]:
            engine_state["throttle"] = 0

    if "throttle" in payload and engine_state["ignition_on"]:
        try:
            t_val = int(payload["throttle"])
            engine_state["throttle"] = max(0, min(t_val, 100))
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid throttle value"}), 400

    if "cooling_fan_mode" in payload:
        mode = str(payload["cooling_fan_mode"]).upper()
        if mode not in ("AUTO", "FORCE_ON"):
            return jsonify({"error": "cooling_fan_mode must be AUTO or FORCE_ON"}), 400
        engine_state["cooling_fan_mode"] = mode

    if "profile" in payload:
        profile = str(payload["profile"]).lower()
        if profile == "diesel":
            engine_state.update({
                "rpm_warn": 3200,
                "rpm_critical": 4500,
                "temp_warn": 90.0,
                "temp_critical": 100.0,
            })
        elif profile == "petrol":
            engine_state.update({
                "rpm_warn": 4500,
                "rpm_critical": 6500,
                "temp_warn": 95.0,
                "temp_critical": 105.0,
            })

    engine_state["updated_at"] = datetime.now(timezone.utc).isoformat()
    return jsonify({"state": engine_state})


@app.get("/api/export.csv")
def export_csv():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Timestamp",
        "Ignition_State",
        "Throttle_Percent",
        "Engine_Speed_RPM",
        "Coolant_Temp_Celsius",
        "Diagnostic_Status",
    ])
    for row in telemetry_log:
        writer.writerow([
            row["timestamp"],
            row["ignition"],
            row["throttle"],
            row["rpm"],
            f"{row['temp']:.1f}",
            row["status"],
        ])

    filename = f"Rotonex_IC_Engine_Telemetry_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )