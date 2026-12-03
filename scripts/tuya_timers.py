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
    """Tidsplanen legges inn som automasjoner (scene-API, tidsbetingelse) i hjemmet til enheten.
    Gamle automasjoner med navn som starter med «smarthus:» slettes først, så skriptet kan kjøres på nytt."""
    cfg = json.load(open("config/engo_schedule.json"))
    dev = cfg["device"]
    token = call("GET", "/v1.0/token?grant_type=1")["access_token"]
    uid = call("GET", f"/v1.0/devices/{dev}", token=token)["uid"]
    homes = call("GET", f"/v1.0/users/{uid}/homes", token=token)
    print("Hjem:", [(h.get("home_id"), h.get("name")) for h in homes])
    home = None
    for h in homes:
        devs = call("GET", f"/v1.0/homes/{h['home_id']}/devices", token=token) or []
        if any(d.get("id") == dev for d in devs):
            home = h["home_id"]; break
    home = home or homes[0]["home_id"]
    print("Bruker hjem", home)
    autos = call("GET", f"/v1.0/homes/{home}/automations", token=token) or []
    for a in autos:
        print(" -", a.get("automation_id") or a.get("id"), a.get("name"), "på" if a.get("enabled") else "av")
    if sys.argv[1:] == ["vis"]:
        for a in autos:
            aid = a.get("automation_id") or a.get("id")
            print(json.dumps(call("GET", f"/v1.0/homes/{home}/automations/{aid}", token=token), ensure_ascii=False, indent=1))
        return
    # Valider alle regler før eksisterende automasjoner slettes
    rules = []
    for tm in cfg["timers"]:
        props = dict(tm["set"]) if isinstance(tm.get("set"), dict) else {tm["code"]: tm["value"]}
        if not props:
            raise ValueError(f"Tom tidsregel: {tm}")
        rules.append((tm, props))
    for a in autos:
        if str(a.get("name", "")).startswith("smarthus:"):
            call("DELETE", f"/v1.0/homes/{home}/automations/{a.get('automation_id') or a.get('id')}", token=token)
            print("Slettet", a.get("name"))
    if cfg.get("fixed"):
        call("POST", f"/v1.0/devices/{dev}/commands", {"commands": cfg["fixed"]}, token)
        print("Satt fast:", cfg["fixed"])
    for tm, props in rules:
        body = {"name": "smarthus: " + tm["alias"], "background": "https://images.tuyaeu.com/smart/rule/cover/house.png", "match_type": 1,
                "conditions": [{"entity_type": 6, "entity_id": "timer", "order_num": 1,
                                "display": {"date": "", "time": tm["time"], "loops": tm["loops"], "timezone_id": TZ}}],
                "actions": [{"entity_id": dev, "action_executor": "dpIssue", "executor_property": props}]}
        try:
            r = call("POST", f"/v1.0/homes/{home}/automations", body, token)
        except RuntimeError as e:
            if "2008" not in str(e) or "dp" not in tm or "value" not in tm: raise
            print("  kode avvist, prøver dp-id", tm["dp"])
            body["actions"][0]["executor_property"] = {str(tm["dp"]): tm["value"]}
            r = call("POST", f"/v1.0/homes/{home}/automations", body, token)
        aid = r if isinstance(r, str) else (r or {}).get("automation_id") or (r or {}).get("id")
        try:
            call("PUT", f"/v1.0/homes/{home}/automations/{aid}/actions/enable", token=token)
        except Exception as e:
            print("  (aktivering:", e, ")")
        print("La inn", tm["time"], tm["loops"], props, "->", aid)
    print("== Etter")
    for a in call("GET", f"/v1.0/homes/{home}/automations", token=token) or []:
        print(" -", a.get("name"), "på" if a.get("enabled") else "av")

if __name__ == "__main__":
    main()
