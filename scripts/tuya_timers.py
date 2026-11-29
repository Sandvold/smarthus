"""Legger tidsplanen i config/engo_schedule.json inn som skytimere i Tuya (kjøres manuelt).
Sletter først timere vi selv har laget (alias starter med «smarthus:»), så alt kan kjøres på nytt.
Med argumentet «vis» listes bare timerne."""
import hashlib, hmac, json, os, sys, time, uuid
import requests

HOST = os.environ.get("TUYA_HOST") or "https://openapi.tuyaeu.com"
CID, SECRET = os.environ["TUYA_ACCESS_ID"], os.environ["TUYA_ACCESS_SECRET"]
TZ = "Europe/Oslo"

def call(method, path, body=None, token=""):
    bs = "" if body is None else json.dumps(body, separators=(",", ":"))
    t, nonce = str(int(time.time() * 1000)), uuid.uuid4().hex
    sts = f"{method}\n{hashlib.sha256(bs.encode()).hexdigest()}\n\n{path}"
    sign = hmac.new(SECRET.encode(), (CID + token + t + nonce + sts).encode(), hashlib.sha256).hexdigest().upper()
    h = {"client_id": CID, "t": t, "nonce": nonce, "sign_method": "HMAC-SHA256", "sign": sign}
    if token: h["access_token"] = token
    if bs: h["Content-Type"] = "application/json"
    r = requests.request(method, HOST + path, headers=h, data=bs or None, timeout=30).json()
    if not r.get("success"):
        raise RuntimeError(f"Tuya-feil {method} {path}: {r.get('code')} {r.get('msg')}")
    return r.get("result")

def main():
    cfg = json.load(open("config/engo_schedule.json"))
    dev = cfg["device"]
    token = call("GET", "/v1.0/token?grant_type=1")["access_token"]
    def show():
        res = call("GET", f"/v2.0/cloud/timer/device/{dev}", token=token) or []
        res = res if isinstance(res, list) else res.get("groups", res.get("list", [res]))
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return res
    cur = show()
    if sys.argv[1:] == ["vis"]:
        return
    ids = []
    def walk(x):
        if isinstance(x, dict):
            if str(x.get("alias_name", "")).startswith("smarthus:") and x.get("timer_id"): ids.append(str(x["timer_id"]))
            for v in x.values(): walk(v)
        elif isinstance(x, list):
            for v in x: walk(v)
    walk(cur)
    if ids:
        call("DELETE", f"/v2.0/cloud/timer/device/{dev}/batch?timer_ids={','.join(ids)}", token=token)
        print("Slettet", len(ids), "gamle timere")
    if cfg.get("fixed"):
        call("POST", f"/v1.0/devices/{dev}/commands", {"commands": cfg["fixed"]}, token)
        print("Satt fast:", cfg["fixed"])
    for tm in cfg["timers"]:
        body = {"alias_name": "smarthus:" + tm["alias"], "time": tm["time"], "timezone_id": TZ, "loops": tm["loops"],
                "functions": [{"code": tm["code"], "value": tm["value"]}]}
        call("POST", f"/v2.0/cloud/timer/device/{dev}", body, token)
        print("La inn", tm["time"], tm["loops"], tm["code"], tm["value"])
    print("== Etter")
    show()

if __name__ == "__main__":
    main()
