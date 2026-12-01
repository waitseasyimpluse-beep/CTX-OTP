import os
import sys
import time
import json
import queue
import threading
import platform as pf
from datetime import datetime

from flask import Flask, render_template, request, jsonify, Response, send_from_directory
from otp_engine import normalize, fmtplus, get_ip, PLATFORMS, verdict

try:
    import psutil
except ImportError:
    psutil = None

app = Flask(__name__, template_folder='templates')

# ═══════════════════════════════════════════════════════════
# GLOBAL STATE
# ═══════════════════════════════════════════════════════════

state_lock = threading.Lock()
active_task = False
stop_requested = threading.Event()

current_job = {
    "status": "idle",
    "phone": "",
    "phone_fmt": "",
    "mode": "single",
    "delay": 60,
    "selected_platforms": [],
    "current_round": 0,
    "stats": {"total": 0, "success": 0, "limit": 0, "fail": 0},
    "logs": []
}

sse_subscribers = []

# ═══════════════════════════════════════════════════════════
# BROADCAST
# ═══════════════════════════════════════════════════════════

def broadcast(data):
    payload = f"data: {json.dumps(data)}\n\n"
    with state_lock:
        dead = []
        for q in sse_subscribers:
            try:
                q.put_nowait(payload)
            except Exception:
                dead.append(q)
        for q in dead:
            if q in sse_subscribers:
                sse_subscribers.remove(q)

# ═══════════════════════════════════════════════════════════
# WORKER
# ═══════════════════════════════════════════════════════════

def run_worker(phone_62, mode, delay, chosen):
    global active_task
    stop_requested.clear()

    with state_lock:
        active_task = True
        current_job.update({
            "status": "running",
            "phone": phone_62,
            "phone_fmt": fmtplus(phone_62),
            "mode": mode,
            "delay": delay,
            "selected_platforms": chosen,
            "current_round": 0,
            "stats": {"total": 0, "success": 0, "limit": 0, "fail": 0},
            "logs": []
        })

    broadcast({
        "type": "job_start",
        "job": {
            "phone_fmt": fmtplus(phone_62),
            "mode": mode,
            "delay": delay,
            "total_platforms": len(chosen)
        }
    })

    round_no = 0
    try:
        while not stop_requested.is_set():
            round_no += 1
            with state_lock:
                current_job["current_round"] = round_no

            broadcast({
                "type": "round_start",
                "round": round_no,
                "timestamp": datetime.now().strftime("%H:%M:%S")
            })

            round_success = 0
            for idx in chosen:
                if stop_requested.is_set():
                    break
                if idx < 1 or idx > len(PLATFORMS):
                    continue

                name, fn, category = PLATFORMS[idx - 1]
                try:
                    resp = fn(phone_62)
                except Exception:
                    resp = None

                status, detail = verdict(resp)

                with state_lock:
                    s = current_job["stats"]
                    s["total"] += 1
                    if status == "SUCCESS":
                        s["success"] += 1
                        round_success += 1
                    elif status == "LIMIT":
                        s["limit"] += 1
                    else:
                        s["fail"] += 1

                    entry = {
                        "round": round_no,
                        "platform_id": idx,
                        "platform_name": name,
                        "category": category,
                        "status": status,
                        "detail": detail,
                        "timestamp": datetime.now().strftime("%H:%M:%S")
                    }
                    current_job["logs"].append(entry)
                    if len(current_job["logs"]) > 500:
                        current_job["logs"].pop(0)

                broadcast({
                    "type": "log",
                    "entry": entry,
                    "stats": current_job["stats"]
                })

                time.sleep(0.4)

            broadcast({
                "type": "round_complete",
                "round": round_no,
                "round_success": round_success,
                "stats": current_job["stats"]
            })

            if mode != "loop" or stop_requested.is_set():
                break

            for elapsed in range(delay):
                if stop_requested.is_set():
                    break
                broadcast({"type": "countdown", "remaining": delay - elapsed})
                time.sleep(1)

    except Exception as e:
        broadcast({"type": "error", "message": str(e)})

    finally:
        with state_lock:
            active_task = False
            current_job["status"] = "stopped" if stop_requested.is_set() else "completed"

        broadcast({
            "type": "job_complete",
            "status": current_job["status"],
            "stats": current_job["stats"]
        })

# ═══════════════════════════════════════════════════════════
# ROUTES
# ═══════════════════════════════════════════════════════════

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.root_path, 'static'),
                               'favicon.ico', mimetype='image/png')

@app.route('/api/info', methods=['GET'])
def api_info():
    ip = get_ip()
    ua = request.headers.get('User-Agent', '')
    forwarded = request.headers.get('X-Forwarded-For', '')
    client_ip = forwarded.split(',')[0].strip() if forwarded else request.remote_addr
    is_android = 'android' in ua.lower()
    is_external = client_ip not in ('127.0.0.1', 'localhost', '::1')

    sys_info = {
        "os": f"{pf.system()} {pf.release()}",
        "python": pf.python_version(),
        "cpu_cores": os.cpu_count(),
        "public_ip": ip,
        "ram": "N/A"
    }
    if psutil:
        mem = psutil.virtual_memory()
        sys_info["ram"] = f"{mem.percent:.1f}% ({mem.used // (1024**3)}G / {mem.total // (1024**3)}G)"

    platforms_meta = [
        {"id": i, "name": name, "category": cat}
        for i, (name, _, cat) in enumerate(PLATFORMS, 1)
    ]

    with state_lock:
        task_active = active_task
        job_snap = dict(current_job)

    return jsonify({
        "system": sys_info,
        "platforms": platforms_meta,
        "total_platforms": len(PLATFORMS),
        "active": task_active,
        "job_status": job_snap["status"],
        "job": job_snap,
        "client": {
            "ip": client_ip,
            "is_android": is_android,
            "is_external": is_external,
            "is_limited": is_android or is_external
        }
    })

@app.route('/api/spam/start', methods=['POST'])
def api_start():
    global active_task
    with state_lock:
        if active_task:
            return jsonify({"success": False, "message": "Proses sedang berjalan!"}), 400

    data = request.get_json() or {}
    p62 = normalize(data.get("phone", ""))
    if not p62:
        return jsonify({"success": False, "message": "Format nomor tidak valid (08xx / 62xx / +62xx)"}), 400

    mode = data.get("mode", "single")
    delay = max(5, int(data.get("delay", 60)))

    raw_platforms = data.get("platforms", [])
    if raw_platforms:
        try:
            chosen = [int(x) for x in raw_platforms if 1 <= int(x) <= len(PLATFORMS)]
        except Exception:
            chosen = list(range(1, len(PLATFORMS) + 1))
    else:
        chosen = list(range(1, len(PLATFORMS) + 1))

    if not chosen:
        chosen = list(range(1, len(PLATFORMS) + 1))

    # Rate-limit untuk android / external
    ua = request.headers.get('User-Agent', '')
    forwarded = request.headers.get('X-Forwarded-For', '')
    client_ip = forwarded.split(',')[0].strip() if forwarded else request.remote_addr
    is_limited = 'android' in ua.lower() or client_ip not in ('127.0.0.1', 'localhost', '::1')
    limit_note = " (mode dibatasi: 1x per platform)" if is_limited else ""
    if is_limited:
        mode = "single"

    threading.Thread(target=run_worker, args=(p62, mode, delay, chosen), daemon=True).start()

    return jsonify({
        "success": True,
        "message": f"Proses dimulai ke {fmtplus(p62)}{limit_note}",
        "target": fmtplus(p62),
        "mode": mode,
        "platforms_count": len(chosen),
        "is_limited": is_limited
    })

@app.route('/api/spam/stop', methods=['POST'])
def api_stop():
    with state_lock:
        if not active_task:
            return jsonify({"success": False, "message": "Tidak ada proses yang berjalan"}), 400
        stop_requested.set()
    return jsonify({"success": True, "message": "Sinyal STOP dikirim"})

@app.route('/api/spam/stream')
def api_stream():
    q = queue.Queue()
    with state_lock:
        sse_subscribers.append(q)

    def gen():
        try:
            with state_lock:
                init = json.dumps({"type": "init", "job": current_job, "active": active_task})
            yield f"data: {init}\n\n"
            while True:
                yield q.get()
        except GeneratorExit:
            with state_lock:
                if q in sse_subscribers:
                    sse_subscribers.remove(q)

    return Response(gen(), mimetype='text/event-stream')

@app.route('/api/status', methods=['GET'])
def api_status():
    with state_lock:
        return jsonify({
            "active": active_task,
            "status": current_job["status"],
            "stats": current_job["stats"],
            "current_round": current_job["current_round"],
            "phone_fmt": current_job["phone_fmt"]
        })

@app.route('/api/platforms', methods=['GET'])
def api_platforms():
    cat_filter = request.args.get('category', '').strip()
    result = []
    for i, (name, _, cat) in enumerate(PLATFORMS, 1):
        if cat_filter and cat.lower() != cat_filter.lower():
            continue
        result.append({"id": i, "name": name, "category": cat})
    return jsonify({"platforms": result, "total": len(result)})

# ═══════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════

if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
    print("=" * 60)
    print("[CTX] OTP Console running at http://127.0.0.1:5000")
    print("[CTX] creator: seth query")
    print("=" * 60)
    app.run(host='0.0.0.0', port=5000, debug=False)
