import { createHash, randomUUID } from 'node:crypto';
import { gunzipSync, gzipSync } from 'node:zlib';

// Bare disse tre pluggene kan styres.
export const PLUGS: Record<string, string> = {
  'lumi.54ef441000760552': 'Lys drivhus',
  'lumi.54ef441000a0c5c6': 'Ventilasjon drivhus',
  'lumi.54ef441000efb484': 'Varme drivhus',
};
const allowed = (process.env.ALLOWED_EMAILS || '').toLowerCase().split(',').map(s => s.trim()).filter(Boolean);
const origins = (process.env.ALLOWED_ORIGINS || '').split(',').map(s => s.trim()).filter(Boolean);
const issuer = process.env.NEON_AUTH_BASE_URL ? new URL(process.env.NEON_AUTH_BASE_URL).origin : '';
const b64u = (s: string) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
let keys: any[] = []; let keysAt = 0;

async function getKeys(force = false) {
  if (!force && keys.length && Date.now() - keysAt < 600000) return keys;
  keys = ((await (await fetch(process.env.NEON_AUTH_JWKS_URL!)).json()) as any).keys || []; keysAt = Date.now(); return keys;
}
async function verify(token: string): Promise<any | null> {
  const [h, p, s] = token.split('.');
  if (!h || !p || !s) return null;
  let head: any, payload: any;
  try { head = JSON.parse(new TextDecoder().decode(b64u(h))); payload = JSON.parse(new TextDecoder().decode(b64u(p))); } catch { return null; }
  if (head.alg !== 'EdDSA') return null;
  let k = (await getKeys()).find(x => x.kid === head.kid) || (await getKeys(true)).find(x => x.kid === head.kid);
  if (!k) return null;
  const key = await crypto.subtle.importKey('jwk', { kty: k.kty, crv: k.crv, x: k.x }, 'Ed25519', false, ['verify']);
  if (!(await crypto.subtle.verify('Ed25519', key, b64u(s), new TextEncoder().encode(h + '.' + p)))) return null;
  if (!payload.exp || payload.exp * 1000 < Date.now()) return null;
  if (payload.iss && new URL(payload.iss).origin !== issuer) return null;
  return payload;
}
export async function sql(query: string, params: unknown[] = []) {
  const u = new URL(process.env.DATABASE_URL!);
  const r = await fetch(`https://${u.host}/sql`, {
    method: 'POST', headers: { 'Neon-Connection-String': process.env.DATABASE_URL!, 'content-type': 'application/json' },
    body: JSON.stringify({ query, params }),
  });
  if (!r.ok) throw new Error('sql ' + r.status);
  return ((await r.json()) as any).rows as any[];
}

type Cfg = { appId: string; keyId: string; appKey: string; url: string; access: string; refresh: string };
async function loadCfg(): Promise<Cfg> {
  const s: Record<string, string> = {};
  for (const r of await sql('select name, value from ctl_secrets')) s[r.name] = r.value;
  const a = (await sql('select access, refresh from aqara_auth where id = 1'))[0];
  if (!s.AQARA_APP_ID || !s.AQARA_KEY_ID || !s.AQARA_APP_KEY || !a) throw new Error('mangler oppsett');
  return { appId: s.AQARA_APP_ID, keyId: s.AQARA_KEY_ID, appKey: s.AQARA_APP_KEY, url: `https://${s.AQARA_REGION || 'open-sg'}.aqara.com/v3.0/open/api`, access: a.access, refresh: a.refresh };
}
async function aqara(c: Cfg, intent: string, data: unknown, useToken = true): Promise<any> {
  const h: Record<string, string> = { Appid: c.appId, Keyid: c.keyId, Nonce: randomUUID().replace(/-/g, ''), Time: String(Date.now()) };
  if (useToken) h.Accesstoken = c.access;
  const str = Object.keys(h).sort((x, y) => x.toLowerCase().localeCompare(y.toLowerCase())).map(k => `${k}=${h[k]}`).join('&') + c.appKey;
  h.Sign = createHash('md5').update(str.toLowerCase()).digest('hex');
  h['Content-Type'] = 'application/json';
  return (await fetch(c.url, { method: 'POST', headers: h, body: JSON.stringify({ intent, data }) })).json();
}
async function call(c: Cfg, intent: string, data: unknown): Promise<any> {
  let r = await aqara(c, intent, data);
  if (r.code === 108 || r.code === 107) {
    const t = await aqara(c, 'config.auth.refreshToken', { refreshToken: c.refresh }, false);
    if (t.result?.accessToken) {
      c.access = t.result.accessToken; c.refresh = t.result.refreshToken || c.refresh;
      await sql('update aqara_auth set access = $1, refresh = $2, updated = now() where id = 1', [c.access, c.refresh]);
      r = await aqara(c, intent, data);
    }
  }
  return r;
}
export async function plugStates(c?: Cfg, only?: string | null) {
  c = c || await loadCfg();
  const out: Record<string, { name: string; on: boolean | null; power: number | null; code: number }> = {};
  for (const [did, name] of Object.entries(PLUGS)) {
    if (only && did !== only) continue;
    const r = await call(c, 'query.resource.value', { resources: [{ subjectId: did, resourceIds: ['4.1.85', '0.12.85'] }] });
    const rs = r.result || [];
    const v = rs.find((x: any) => x.resourceId === '4.1.85')?.value;
    const w = rs.find((x: any) => x.resourceId === '0.12.85')?.value;
    out[did] = { name, on: v == null || v === '' ? null : v === '1', power: w == null || w === '' || isNaN(Number(w)) ? null : Number(w), code: r.code };
    if (r.code === 0 && out[did].on != null) {
      try {
        await sql('create table if not exists plug_state (did text primary key, name text, on_state boolean, power double precision, ts timestamptz not null default now())');
        await sql('insert into plug_state (did, name, on_state, power, ts) values ($1,$2,$3,$4,now()) on conflict (did) do update set name=$2, on_state=$3, power=$4, ts=now()', [did, name, out[did].on, out[did].power]);
      } catch {}
    }
  }
  return out;
}
async function setPlug(did: string, on: boolean) {
  const c = await loadCfg();
  const r = await call(c, 'write.resource.device', [{ subjectId: did, resources: [{ resourceId: '4.1.85', value: on ? '1' : '0' }] }]);
  return { code: r.code, message: r.messageDetail || r.message || null };
}

// Låser terrassedøren (Yale) via en Homey-webhook. Låsing er standard; opplåsing (unlock: true) tillates bare når HOMEY_UNLOCK_URL er satt, og logges i ctl_log.
async function lockTerrasse(email: string, unlock = false, door = 'terrasse'): Promise<[unknown, number]> {
  await sql('create table if not exists ctl_log (ts timestamptz not null default now(), email text, did text, action text, code int, message text)');
  const url = (await sql('select value from ctl_secrets where name = $1', [(unlock ? 'HOMEY_UNLOCK_URL' : 'HOMEY_LOCK_URL') + (door === 'inngang' ? '_INNGANG' : '')]))[0]?.value;
  if (!url) return [{ error: unlock ? 'Opplåsing er ikke satt opp ennå' : 'Homey-lås er ikke satt opp ennå' }, 503];
  const recent = await sql("select 1 from ctl_log where did = $1 and ts > now() - interval '10 seconds' limit 1", [door]);
  if (recent.length) return [{ error: 'for raskt, vent noen sekunder' }, 429];
  let code = 0, msg: string | null = null;
  try {
    const m = url.match(/^https:\/\/webhook\.homey\.app\/([^/]+)\/([^/?]+)/);
    const get = (u: string) => fetch(u, { method: 'GET', signal: AbortSignal.timeout(4000) }).then(x => x.status).catch(() => -1);
    // Eldre Homey Pro (2016–2019, 24-tegns ID) nås via connect.athom.com. Prøv den først, fall tilbake til webhook.homey.app ved feil.
    const old = m && /^[0-9a-f]{24}$/.test(m[1]) ? await get(`https://${m[1]}.connect.athom.com/api/manager/logic/webhook/${m[2]}?tag=web`) : null;
    const oldOk = old !== null && old >= 200 && old < 300;
    const nw = oldOk ? null : await get(url);
    const ok = oldOk || (nw !== null && nw >= 200 && nw < 300);
    code = ok ? 0 : (nw ?? old ?? -1);
    msg = (ok ? 'Success' : 'Feil') + ' old:' + (old ?? '-') + ' new:' + (nw ?? '-');
  } catch { code = -1; msg = 'ingen kontakt med Homey'; }
  await sql('insert into ctl_log (email, did, action, code, message) values ($1,$2,$3,$4,$5)', [email, door, unlock ? 'lås opp' : 'lås', code, msg]);
  return code === 0 ? [{ ok: true, did: door, action: unlock ? 'lås opp' : 'lås' }, 200] : [{ error: 'Homey svarte ikke: ' + msg }, 502];
}

// ---------- Styring av flere leverandører (alt på hvitliste, bekreftes med avlesing) ----------
const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));
async function secretsMap() { const s: Record<string, string> = {}; for (const r of await sql('select name, value from ctl_secrets')) s[r.name] = r.value; return s; }
const form = (o: Record<string, string>) => new URLSearchParams(o);
type Out = [Record<string, unknown>, number];

// Shelly (Stikk oppvarmet drivhus): kun kanalene fra config/shelly.json.
const SHELLY_DEV = '98a3167b1668';
const SHELLY_CH: Record<string, string> = { '0': 'Vekstlys', '1': 'Ventilasjonsvifte', '2': 'Inkbird innerdrivhus', '3': 'Uttak 4' };
function shellyBase(s: Record<string, string>) { const v = (s.SHELLY_SERVER || '').trim().replace(/\/$/, ''); return v ? (v.startsWith('http') ? v : 'https://' + v) : ''; }
async function shellyOutput(s: Record<string, string>, ch: string): Promise<{ on: boolean; power: number | null } | null> {
  const r: any = await (await fetch(shellyBase(s) + '/device/all_status', { method: 'POST', body: form({ auth_key: s.SHELLY_AUTH_KEY }), signal: AbortSignal.timeout(8000) })).json();
  const sw = r?.data?.devices_status?.[SHELLY_DEV]?.['switch:' + ch];
  return typeof sw?.output === 'boolean' ? { on: sw.output, power: typeof sw.apower === 'number' ? sw.apower : null } : null;
}
async function actShelly(b: any): Promise<Out> {
  const ch = String(b.ch);
  if (!(ch in SHELLY_CH) || typeof b.on !== 'boolean') return [{ error: 'ugyldig kanal eller verdi' }, 400];
  if (ch === '2' && b.on === false) return [{ error: 'Dette uttaket gir strøm til Inkbirden i innerdrivhuset og skal alltid stå på' }, 403];
  const s = await secretsMap();
  if (!s.SHELLY_AUTH_KEY || !shellyBase(s)) return [{ error: 'Shelly er ikke satt opp ennå (kjør Hent målinger)' }, 503];
  let r: any = await (await fetch(shellyBase(s) + '/device/relay/control', { method: 'POST', body: form({ id: SHELLY_DEV, channel: ch, turn: b.on ? 'on' : 'off', auth_key: s.SHELLY_AUTH_KEY }), signal: AbortSignal.timeout(8000) })).json().catch(() => ({}));
  if (!r.isok) { // nyere API som reserve
    r = await (await fetch(shellyBase(s) + '/v2/devices/api/set/switch?auth_key=' + encodeURIComponent(s.SHELLY_AUTH_KEY), { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ id: SHELLY_DEV, channel: Number(ch), on: b.on }), signal: AbortSignal.timeout(8000) })).json().catch(() => ({}));
    if (r.isok === false || r.error) return [{ error: 'Shelly svarte: ' + JSON.stringify(r.errors || r.error || r).slice(0, 80) }, 502];
  }
  await sleep(1500);
  const now = await shellyOutput(s, ch).catch(() => null);
  if (now) { try {
    await sql('create table if not exists plug_state (did text primary key, name text, on_state boolean, power double precision, ts timestamptz not null default now())');
    await sql('insert into plug_state (did, name, on_state, power, ts) values ($1,$2,$3,$4,now()) on conflict (did) do update set name=$2, on_state=$3, power=$4, ts=now()', ['shelly:' + SHELLY_DEV + ':' + ch, SHELLY_CH[ch], now.on, now.power]);
  } catch {} }
  return [{ ok: true, name: SHELLY_CH[ch], on: b.on, state: now ? now.on : null, power: now ? now.power : null }, 200];
}

// Adax: innstilt temperatur 5–30 °C, kun rom som finnes på kontoen.
async function adaxToken(s: Record<string, string>) {
  const t: any = await (await fetch('https://api-1.adax.no/client-api/auth/token', { method: 'POST', body: form({ grant_type: 'password', username: s.ADAX_ACCOUNT_ID, password: s.ADAX_PASSWORD }), signal: AbortSignal.timeout(8000) })).json();
  return t.access_token as string | undefined;
}
async function adaxRooms(tok: string) { return ((await (await fetch('https://api-1.adax.no/client-api/rest/v1/content/', { headers: { Authorization: 'Bearer ' + tok }, signal: AbortSignal.timeout(8000) })).json()) as any).rooms as any[] || []; }
async function actAdax(b: any): Promise<Out> {
  const t = Number(b.target);
  if (!Number.isFinite(t) || t < 5 || t > 30 || Math.round(t * 2) !== t * 2) return [{ error: 'temperatur må være 5–30 °C i steg på 0,5' }, 400];
  const s = await secretsMap();
  if (!s.ADAX_ACCOUNT_ID || !s.ADAX_PASSWORD) return [{ error: 'Adax er ikke satt opp ennå (kjør Hent målinger)' }, 503];
  const tok = await adaxToken(s); if (!tok) return [{ error: 'Adax-innlogging feilet' }, 502];
  const room = (await adaxRooms(tok)).find(r => String(r.id) === String(b.room));
  if (!room) return [{ error: 'ukjent rom' }, 400];
  const r = await fetch('https://api-1.adax.no/client-api/rest/v1/control/', { method: 'POST', headers: { Authorization: 'Bearer ' + tok, 'content-type': 'application/json' }, body: JSON.stringify({ rooms: [{ id: room.id, targetTemperature: String(Math.round(t * 100)) }] }), signal: AbortSignal.timeout(8000) });
  if (!r.ok) return [{ error: 'Adax svarte HTTP ' + r.status }, 502];
  try {
    await sql('create table if not exists plug_state (did text primary key, name text, on_state boolean, power double precision, ts timestamptz not null default now())');
    await sql('insert into plug_state (did, name, on_state, power, ts) values ($1,$2,null,$3,now()) on conflict (did) do update set name=$2, on_state=null, power=$3, ts=now()', ['adax:' + room.id, room.name, t]);
  } catch {}
  await sleep(1500);
  const now = (await adaxRooms(tok).catch(() => [])).find(x => String(x.id) === String(room.id));
  return [{ ok: true, name: room.name, target: t, state: now?.targetTemperature != null ? now.targetTemperature / 100 : null }, 200];
}

// Gardena: kun ventiler. Start vanning 1–30 min, eller stopp.
const GB = 'https://api.smart.gardena.dev/v1';
async function gardenaFind(s: Record<string, string>, id: string) {
  for (const [cid, sec] of [[s.GARDENA_CLIENT_ID, s.GARDENA_CLIENT_SECRET], [s.GARDENA_CLIENT_ID_2, s.GARDENA_CLIENT_SECRET_2]]) {
    if (!cid || !sec) continue;
    const t: any = await (await fetch('https://api.authentication.husqvarnagroup.dev/v1/oauth2/token', { method: 'POST', body: form({ grant_type: 'client_credentials', client_id: cid, client_secret: sec }), signal: AbortSignal.timeout(8000) })).json().catch(() => ({}));
    if (!t.access_token) continue;
    const h = { Authorization: 'Bearer ' + t.access_token, 'X-Api-Key': cid, 'Authorization-Provider': 'husqvarna', 'Content-Type': 'application/vnd.api+json' };
    const locs: any = await (await fetch(GB + '/locations', { headers: h, signal: AbortSignal.timeout(8000) })).json().catch(() => ({}));
    for (const l of locs.data || []) {
      const d: any = await (await fetch(`${GB}/locations/${l.id}`, { headers: h, signal: AbortSignal.timeout(8000) })).json().catch(() => ({}));
      const inc = d.included || [];
      const v = inc.find((x: any) => x.type === 'VALVE' && x.id === id);
      if (v) return { h, loc: l.id, name: inc.find((x: any) => x.type === 'COMMON' && x.id === id)?.attributes?.name?.value || id };
    }
  }
  return null;
}
async function actGardena(b: any): Promise<Out> {
  if (typeof b.id !== 'string' || !['start', 'stop'].includes(b.cmd)) return [{ error: 'ugyldig' }, 400];
  const min = Number(b.minutes);
  if (b.cmd === 'start' && !(Number.isInteger(min) && min >= 1 && min <= 30)) return [{ error: 'vanningstid må være 1–30 minutter' }, 400];
  const s = await secretsMap();
  if (!s.GARDENA_CLIENT_ID) return [{ error: 'Gardena er ikke satt opp ennå (kjør Hent målinger)' }, 503];
  const f = await gardenaFind(s, b.id); if (!f) return [{ error: 'fant ikke ventilen' }, 404];
  const attributes: any = b.cmd === 'start' ? { command: 'START_SECONDS_TO_OVERRIDE', seconds: min * 60 } : { command: 'STOP_UNTIL_NEXT_TASK' };
  const r = await fetch(`${GB}/command/${b.id}`, { method: 'PUT', headers: f.h, body: JSON.stringify({ data: { id: 'ctl-' + Date.now(), type: 'VALVE_CONTROL', attributes } }), signal: AbortSignal.timeout(8000) });
  if (!(r.status >= 200 && r.status < 300)) return [{ error: 'Gardena svarte HTTP ' + r.status }, 502];
  await sleep(2500);
  const d: any = await (await fetch(`${GB}/locations/${f.loc}`, { headers: f.h, signal: AbortSignal.timeout(8000) })).json().catch(() => ({}));
  const act = (d.included || []).find((x: any) => x.type === 'VALVE' && x.id === b.id)?.attributes?.activity?.value ?? null;
  return [{ ok: true, name: f.name, cmd: b.cmd, state: act }, 200];
}

// Zaptec: kun pause (506) og fortsett (507), med tilstandssjekk. Aldri omstart eller firmware.
async function actZaptec(b: any): Promise<Out> {
  if (typeof b.id !== 'string' || !['pause', 'resume'].includes(b.cmd)) return [{ error: 'ugyldig' }, 400];
  const s = await secretsMap();
  if (!s.ZAPTEC_USERNAME || !s.ZAPTEC_PASSWORD) return [{ error: 'Zaptec er ikke satt opp ennå (kjør Hent målinger)' }, 503];
  const t: any = await (await fetch('https://api.zaptec.com/oauth/token', { method: 'POST', body: form({ grant_type: 'password', username: s.ZAPTEC_USERNAME, password: s.ZAPTEC_PASSWORD }), signal: AbortSignal.timeout(8000) })).json().catch(() => ({}));
  if (!t.access_token) return [{ error: 'Zaptec-innlogging feilet' }, 502];
  const H = { Authorization: 'Bearer ' + t.access_token };
  const chs: any = await (await fetch('https://api.zaptec.com/api/chargers', { headers: H, signal: AbortSignal.timeout(8000) })).json().catch(() => ({}));
  if (b.id !== '8ee4fdf5-b4f3-4093-980c-09f964153f25') return [{ error: 'ukjent lader' }, 404];
  const ch = (chs.Data || []).find((c: any) => c.Id === b.id); if (!ch) return [{ error: 'ukjent lader' }, 404];
  const state = async () => { const st: any = await (await fetch(`https://api.zaptec.com/api/chargers/${b.id}/state`, { headers: H, signal: AbortSignal.timeout(8000) })).json().catch(() => []); const m: Record<number, string> = {}; for (const x of st || []) m[x.StateId] = x.ValueAsString; return { mode: Number(m[710]), final: m[718] }; };
  const s0 = await state();
  if (b.cmd === 'pause' && s0.mode !== 3) return [{ error: 'Laderen lader ikke akkurat nå, så den kan ikke pauses' }, 409];
  if (b.cmd === 'resume' && !(s0.mode === 5 && s0.final === '1')) return [{ error: 'Laderen står ikke pauset av en pausekommando, så «fortsett» brukes ikke' }, 409];
  const r = await fetch(`https://api.zaptec.com/api/chargers/${b.id}/sendCommand/${b.cmd === 'pause' ? 506 : 507}`, { method: 'POST', headers: { ...H, 'content-type': 'application/json' }, signal: AbortSignal.timeout(10000) });
  if (!(r.status >= 200 && r.status < 300)) return [{ error: 'Zaptec svarte HTTP ' + r.status }, 502];
  await sleep(3000);
  const s1 = await state().catch(() => null);
  return [{ ok: true, name: ch.Name || ch.DeviceId, cmd: b.cmd, state: s1 ? s1.mode : null }, 200];
}

// Klipper og Daikin via Homey: én webhook-flow (smarthus_styring) som kjører et HomeyScript med hemmelig tekst + kommando.
async function actHomey(b: any): Promise<Out> {
  const dev = String(b.dev), cmd = String(b.cmd);
  const okMower = (dev === 'a1' || dev === 'a3') && ['start', 'dock', 'resume', 'status'].includes(cmd);
  let val = '';
  if (dev === 'daikin' && (cmd === 'on' || cmd === 'off')) val = '';
  else if (dev === 'daikin' && cmd === 'temp') { const t = Number(b.value); if (!(t >= 10 && t <= 30) || (t * 2) % 1) return [{ error: 'ugyldig temperatur (10–30 i 0,5-steg)' }, 400]; val = String(t); }
  else if (!okMower) return [{ error: 'ugyldig kommando' }, 400];
  const sec = await secretsMap();
  const m = sec.HOMEY_LOCK_URL?.match(/^https:\/\/webhook\.homey\.app\/([0-9a-f]{24})\//);
  if (!m || !sec.HOMEY_CMD_SECRET) return [{ error: 'Homey-styring er ikke satt opp ennå' }, 503];
  const t0 = Date.now() - 1000;
  const tag = encodeURIComponent([sec.HOMEY_CMD_SECRET, dev, cmd, val].join('|'));
  const code = await fetch(`https://${m[1]}.connect.athom.com/api/manager/logic/webhook/smarthus_styring?tag=${tag}`, { signal: AbortSignal.timeout(5000) }).then(x => x.status).catch(() => -1);
  if (code < 200 || code >= 300) return [{ error: 'Homey svarte ikke (' + code + ')' }, 502];
  for (let i = 0; i < 8; i++) {
    await new Promise(r => setTimeout(r, 2000));
    const r = (await sql("select name, on_state, power, ts from plug_state where did = $1", ['homey:' + dev]))[0];
    if (r && new Date(r.ts).getTime() > t0) return [{ ok: true, status: r.name, on: r.on_state, temp: r.power }, 200];
  }
  return [{ ok: true, status: null }, 200];
}


// Tuya: varmepumpe Arendal. Kun av/på (switch) og temperatur (temp_set 5–80).
const TUYA_HP = 'bfd14e6aab2c5f419al41c';
// Samme gulvplan som config/engo_schedule.json (leses fra site_files hvis synkronisert, ellers standardverdiene under).
async function engoPlanNow(devId: string): Promise<{ min: number; warm: string }> {
  const now = new Date();
  try {
    const cfg: any = await siteJson('engo_schedule.json');
    const tms: any[] = Array.isArray(cfg?.device_timers?.[devId]) && cfg.device_timers[devId].length ? cfg.device_timers[devId] : cfg?.timers;
    if (Array.isArray(tms) && tms.length) {
      for (let back = 0; back < 8; back++) {
        const d = new Date(now.getTime() - back * 86400000);
        const p = new Intl.DateTimeFormat('en-GB', { timeZone: 'Europe/Oslo', weekday: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).formatToParts(d);
        const wd = p.find(x => x.type === 'weekday')!.value;
        const idx = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'].indexOf(wd);
        const hm = `${p.find(x => x.type === 'hour')!.value}:${p.find(x => x.type === 'minute')!.value}`;
        const cands = tms.filter((t: any) => t.loops?.[idx] === '1' && (back > 0 || t.time <= hm));
        if (cands.length) {
          cands.sort((a: any, b: any) => (a.time < b.time ? 1 : -1));
          const want: any = { ...(cands[0].set || {}) };
          const ov = cfg.overrides?.[devId] || {};
          for (const [k, m] of Object.entries(ov)) {
            if (k in want && m && typeof m === 'object' && String(want[k]) in (m as any)) want[k] = (m as any)[String(want[k])];
          }
          if (typeof want.min_heat_temp_set_f === 'number') return { min: want.min_heat_temp_set_f, warm: String(want.warm_floor ?? 'OFF') };
        }
      }
    }
  } catch {}
  const p = new Intl.DateTimeFormat('en-GB', { timeZone: 'Europe/Oslo', weekday: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).formatToParts(now);
  const wd = p.find(x => x.type === 'weekday')!.value, hm = Number(p.find(x => x.type === 'hour')!.value) * 60 + Number(p.find(x => x.type === 'minute')!.value);
  const work = !['Sat', 'Sun'].includes(wd);
  let fl = (hm < 360 || hm >= 1200 || (work && hm >= 480 && hm < 840)) ? 120 : 200;
  if (devId === TUYA_ENGO_KR && fl === 120) fl = 160;
  return { min: fl, warm: fl >= 200 ? '3' : 'OFF' };
}
// Engo EONE gulvvarmetermostat Oslo (Zigbee via Tuya-gateway). Kun av/på og temp_set 5–30 °C (tideler i Tuya).
const TUYA_ENGO = 'bfe83cd6a52d86835dpyed';
// Engo i Kristians rom (samme modell og samme gulvplan som gangen).
const TUYA_ENGO_KR = 'bfdc3a9fc7e8fee00dg4ep';
const TUYA_ENGO_EM = 'bf0761889b1dc6f8deqvax';
async function tuyaCall(s: Record<string, string>, method: string, path: string, body: unknown, token = ''): Promise<any> {
  const host = (s.TUYA_HOST || 'https://openapi.tuyaeu.com').replace(/\/$/, '');
  const bs = body === undefined ? '' : JSON.stringify(body);
  const hex = (u: ArrayBuffer) => [...new Uint8Array(u)].map(x => x.toString(16).padStart(2, '0')).join('');
  const sha = hex(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(bs)));
  const t = String(Date.now()), nonce = crypto.randomUUID().replace(/-/g, '');
  const key = await crypto.subtle.importKey('raw', new TextEncoder().encode(s.TUYA_ACCESS_SECRET), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  const sign = hex(await crypto.subtle.sign('HMAC', key, new TextEncoder().encode(s.TUYA_ACCESS_ID + token + t + nonce + `${method}\n${sha}\n\n${path}`))).toUpperCase();
  const h: Record<string, string> = { client_id: s.TUYA_ACCESS_ID, t, nonce, sign_method: 'HMAC-SHA256', sign };
  if (token) h.access_token = token;
  if (bs) h['content-type'] = 'application/json';
  return (await fetch(host + path, { method, headers: h, body: bs || undefined, signal: AbortSignal.timeout(8000) })).json();
}
async function actTuya(b: any): Promise<Out> {
  const cmd = String(b.cmd), engo = b.dev === 'engo' || b.dev === 'engo_kr' || b.dev === 'engo_em', dev = b.dev === 'engo_kr' ? TUYA_ENGO_KR : b.dev === 'engo_em' ? TUYA_ENGO_EM : engo ? TUYA_ENGO : TUYA_HP;
  if (b.dev != null && !engo) return [{ error: 'ukjent enhet' }, 400];
  let commands: { code: string; value: unknown }[];
  if (cmd === 'on' || cmd === 'off') commands = [{ code: 'switch', value: cmd === 'on' }];
  else if (engo && cmd === 'temp') {
    const t = Number(b.value);
    if (!Number.isFinite(t) || t < 5 || t > 30 || Math.round(t * 2) !== t * 2) return [{ error: 'temperatur må være 5–30 °C i steg på 0,5' }, 400];
    commands = [{ code: 'temp_set', value: Math.round(t * 10) }];
  } else if (engo && cmd === 'holiday') {
    // Ferie: lav gulvgrense, ferietemperatur i 30 dager (avsluttes av «Åpne Oslo»). run_mode sendes i eget kall etterpå.
    const t = Number(b.value), f = Number(b.floor ?? 5);
    if (!(t >= 5 && t <= 20) || !(f >= 5 && f <= 15)) return [{ error: 'ferie: temp 5–20 og gulv 5–15 °C' }, 400];
    commands = [{ code: 'min_heat_temp_set_f', value: Math.round(f * 10) }, { code: 'warm_floor', value: 'OFF' }, { code: 'holiday_temp_set', value: Math.round(t * 10) }, { code: 'holiday_days_set', value: 30 }];
  } else if (engo && cmd === 'program') {
    const fl = await engoPlanNow(dev);
    commands = [{ code: 'run_mode', value: 'program' }, { code: 'min_heat_temp_set_f', value: fl.min }, { code: 'warm_floor', value: fl.warm }];
  } else if (engo && (cmd === 'floor_max' || cmd === 'floor_min')) {
    // Gulvgrenser: maks 18–28 °C (beskytter gulvet), min 5–22 °C. Steg 0,5.
    const t = Number(b.value), [lo, hi] = cmd === 'floor_max' ? [18, 28] : [5, 22];
    if (!Number.isFinite(t) || t < lo || t > hi || Math.round(t * 2) !== t * 2) return [{ error: `gulvgrense må være ${lo}–${hi} °C i steg på 0,5` }, 400];
    commands = [{ code: cmd === 'floor_max' ? 'max_heat_temp_set_f' : 'min_heat_temp_set_f', value: Math.round(t * 10) }];
  } else if (cmd === 'temp') {
    const t = Number(b.value);
    if (!Number.isInteger(t) || t < 5 || t > 80) return [{ error: 'temperatur må være et helt tall 5–80 °C' }, 400];
    commands = [{ code: 'temp_set', value: t }];
  } else return [{ error: 'ukjent kommando' }, 400];
  const s = await secretsMap();
  if (!s.TUYA_ACCESS_ID || !s.TUYA_ACCESS_SECRET) return [{ error: 'Tuya er ikke satt opp ennå (kjør Hent målinger)' }, 503];
  const tk = await tuyaCall(s, 'GET', '/v1.0/token?grant_type=1', undefined);
  if (!tk.success) return [{ error: 'Tuya-innlogging feilet: ' + String(tk.msg).slice(0, 60) }, 502];
  const token = tk.result.access_token;
  const r = await tuyaCall(s, 'POST', `/v1.0/devices/${dev}/commands`, { commands }, token);
  if (!r.success) return [{ error: 'Tuya svarte: ' + String(r.msg || r.code).slice(0, 80) }, 502];
  if (engo && cmd === 'holiday') {
    await sleep(1000);
    const r2 = await tuyaCall(s, 'POST', `/v1.0/devices/${dev}/commands`, { commands: [{ code: 'run_mode', value: 'holiday' }] }, token);
    if (!r2.success) return [{ error: 'Tuya feriemodus svarte: ' + String(r2.msg || r2.code).slice(0, 80) }, 502];
  }
  await sleep(2000);
  let st = await tuyaCall(s, 'GET', `/v1.0/devices/${dev}/status`, undefined, token);
  let get = (c: string) => (st.result || []).find((x: any) => x.code === c)?.value;
  if (engo && cmd === 'holiday' && get('run_mode') !== 'holiday') {
    await tuyaCall(s, 'POST', `/v1.0/devices/${dev}/commands`, { commands: [{ code: 'run_mode', value: 'holiday' }] }, token);
    await sleep(1500);
    st = await tuyaCall(s, 'GET', `/v1.0/devices/${dev}/status`, undefined, token);
    get = (c: string) => (st.result || []).find((x: any) => x.code === c)?.value;
  }
  const ts = get('temp_set'), rm = get('run_mode');
  const fx = get('max_heat_temp_set_f'), fn = get('min_heat_temp_set_f');
  if (engo && cmd === 'floor_min' && typeof fx === 'number' && Math.round(Number(b.value) * 10) >= fx) { /* termostaten avgjør; vi bare rapporterer */ }
  return [{ ok: true, on: typeof get('switch') === 'boolean' ? get('switch') : null, temp: typeof ts === 'number' ? (engo ? ts / 10 : ts) : null, fmax: typeof fx === 'number' ? fx / 10 : null, fmin: typeof fn === 'number' ? fn / 10 : null, run_mode: rm ?? null }, 200];
}


// Microtemp (OJ Electronics, uoffisielt API): manuell temperatur eller tilbake til timeplan. Timeplanen sendes uendret tilbake.
async function actMicrotemp(b: any): Promise<Out> {
  const s = await secretsMap();
  if (!s.OJ_USERNAME || !s.OJ_PASSWORD || !s.OJ_API_KEY) return [{ error: 'Microtemp er ikke satt opp ennå (kjør Hent målinger)' }, 503];
  const serial = String(b.serial || ''), cmd = String(b.cmd);
  if (!/^[A-Za-z0-9\-]{3,40}$/.test(serial)) return [{ error: 'ugyldig termostat' }, 400];
  let temp = 0;
  if (cmd === 'temp') { temp = Number(b.value); if (!Number.isFinite(temp) || temp < 5 || temp > 35 || Math.round(temp * 2) !== temp * 2) return [{ error: 'temperatur må være 5–35 °C i steg på 0,5' }, 400]; }
  else if (cmd !== 'schedule') return [{ error: 'ukjent kommando' }, 400];
  const host = 'https://' + (s.OJ_HOST || 'owd5-mh015-app.ojelectronics.com'), key = s.OJ_API_KEY;
  const login: any = await (await fetch(host + '/api/UserProfile/SignIn', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ APIKEY: key, ClientSWVersion: 1, CustomerId: Number(s.OJ_CUSTOMER_ID || 15), UserName: s.OJ_USERNAME, Password: s.OJ_PASSWORD }), signal: AbortSignal.timeout(10000) })).json().catch(() => ({}));
  if (!login.SessionId) return [{ error: 'Microtemp-innlogging avvist' }, 502];
  const sid = login.SessionId as string;
  const list = async () => {
    const g: any = await (await fetch(`${host}/api/Group/GroupContents?sessionid=${encodeURIComponent(sid)}&APIKEY=${encodeURIComponent(key)}`, { signal: AbortSignal.timeout(10000) })).json();
    return g;
  };
  const g0 = await list();
  let th: any = null;
  for (const grp of g0.GroupContents || []) for (const t of grp.Thermostats || []) if (String(t.SerialNumber) === serial) th = t;
  if (!th) return [{ error: 'fant ikke termostaten' }, 404];
  const mode = cmd === 'temp' ? 3 : 1;
  const sp = cmd === 'temp' ? Math.round(temp * 100) : th.ManualModeSetpoint;
  if (cmd === 'temp' && (sp < (th.MinSetpoint ?? 0) || sp > (th.MaxSetpoint ?? 99999))) return [{ error: 'utenfor termostatens grenser' }, 400];
  const body = { APIKEY: key, SetGroup: {
    ExcludeVacationData: false, GroupId: th.GroupId, GroupName: th.GroupName,
    BoostEndTime: th.BoostEndTime, ComfortEndTime: th.ComfortEndTime, ComfortSetpoint: th.ComfortSetpoint,
    LastPrimaryModeIsAuto: mode === 1 ? true : th.RegulationMode === 1,
    ManualModeSetpoint: sp, RegulationMode: mode, Schedule: th.Schedule,
    VacationEnabled: th.VacationEnabled, VacationBeginDay: th.VacationBeginDay, VacationEndDay: th.VacationEndDay, VacationTemperature: th.VacationTemperature,
  } };
  const r: any = await (await fetch(`${host}/api/Group/UpdateGroup?sessionid=${encodeURIComponent(sid)}`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(10000) })).json().catch(() => ({}));
  if ((r.ErrorCode != null && r.ErrorCode !== 0) || (r.ErrorCode == null && !r.Success)) return [{ error: 'Microtemp svarte med feil' + (r.ErrorCode != null ? ' (kode ' + r.ErrorCode + ')' : '') }, 502];
  await sleep(2000);
  let now: any = null;
  try { const g1 = await list(); for (const grp of g1.GroupContents || []) for (const t of grp.Thermostats || []) if (String(t.SerialNumber) === serial) now = t; } catch {}
  return [{ ok: true, mode: now ? now.RegulationMode : null, set: now && now.RegulationMode === 3 ? now.ManualModeSetpoint / 100 : null }, 200];
}

async function actDispatch(email: string, b: any): Promise<Out> {
  if (b.act === 'program_engo' || b.act === 'program_effektvakt' || b.act === 'program_calib' || b.act === 'program_calib_del') return actProgram(email, b);
  if (b.act === 'ventilasjon') { try { const m = await ventQueue(email, String(b.field || ''), Number(b.value)); return [m.startsWith('✓') ? { ok: true, message: m } : { error: m }, m.startsWith('✓') ? 200 : 400]; } catch (e: any) { return [{ error: 'ventilasjon: ' + String(e?.message || e).slice(0, 80) }, 500]; } }
  if (b.act === 'salus') { try { const m = await salusQueue(email, Number(b.value), String(b.device || 'alle')); return [m.startsWith('✓') ? { ok: true, message: m } : { error: m }, m.startsWith('✓') ? 200 : 400]; } catch (e: any) { return [{ error: 'salus: ' + String(e?.message || e).slice(0, 80) }, 502]; } }
  const key = b.act === 'shelly' ? 'shelly:' + b.ch : b.act === 'adax' ? 'adax:' + b.room : b.act === 'gardena' ? 'gardena:' + b.id : b.act === 'zaptec' ? 'zaptec:' + b.id : b.act === 'homey' ? 'homey:' + b.dev : b.act === 'tuya' ? (b.dev === 'engo' || b.dev === 'engo_kr' || b.dev === 'engo_em' ? 'tuya:' + b.dev : 'tuya:hp') : b.act === 'microtemp' ? 'microtemp:' + String(b.serial).slice(0, 20) : '';
  if (!key) return [{ error: 'ukjent handling' }, 400];
  await sql('create table if not exists ctl_log (ts timestamptz not null default now(), email text, did text, action text, code int, message text)');
  if ((await sql("select 1 from ctl_log where did = $1 and ts > now() - interval '3 seconds' limit 1", [key])).length) return [{ error: 'for raskt, vent noen sekunder' }, 429];
  let res: Out;
  try { res = b.act === 'shelly' ? await actShelly(b) : b.act === 'adax' ? await actAdax(b) : b.act === 'gardena' ? await actGardena(b) : b.act === 'homey' ? await actHomey(b) : b.act === 'tuya' ? await actTuya(b) : b.act === 'microtemp' ? await actMicrotemp(b) : await actZaptec(b); }
  catch (e: any) { res = [{ error: 'ingen kontakt: ' + String(e?.message || e).slice(0, 60) }, 502]; }
  const [body, st] = res;
  const what = b.act === 'shelly' ? (b.on ? 'på' : 'av') : b.act === 'adax' ? 'sett ' + b.target : (b.act === 'homey' || b.act === 'tuya' || b.act === 'microtemp') ? b.cmd + (b.value != null ? ' ' + b.value : '') : b.cmd === 'start' ? 'start ' + b.minutes + ' min' : b.cmd;
  await sql('insert into ctl_log (email, did, action, code, message) values ($1,$2,$3,$4,$5)', [email, key, what, st === 200 ? 0 : st, st === 200 ? null : String(body.error).slice(0, 120)]);
  return res;
}

// ---------- Scener fra Homey eller nettsiden (Steng/Åpne), faste verdier ----------
const SCENES: Record<string, any> = {
  close: { oslo: { mt: 12, ax: 12, dk: 14, engo: { holiday: 12, floor: 5 }, door: ['terrasse', 'Terrasedør'] }, arendal: { ax: 10, sa: 12, hp: 25, vent: { mode: 1, airflow: 2, temp: 12 }, door: ['inngang', 'Inngangsdør'] } },
  open: { arendal: { ax: 20, sa: 25, hp: 40, vent: { mode: 1, airflow: 3, temp: 20 } }, oslo: { sched: true, engo: true, dk: 21, ax: { '141398': 19, '142515': 21, '161717': 18, '1487820': 10, '1676790': 16 } } },
};
async function setClosedPlace(place: string, closed: boolean, c: any) {
  await sql('create table if not exists smarthus_cfg (key text primary key, value jsonb not null, updated_at timestamptz not null default now())');
  const cur: Record<string, any> = (await sql("select value from smarthus_cfg where key = 'closed_places'"))[0]?.value || {};
  const next = { ...cur };
  if (closed) next[place] = { closed: true, since: new Date().toISOString(), adax: typeof c.ax === 'number' ? c.ax : null, ...(c.engo ? { engo: c.engo } : {}) };
  else delete next[place];
  const raw = JSON.stringify(next);
  await sql("insert into smarthus_cfg (key, value, updated_at) values ('closed_places', $1::jsonb, now()) on conflict (key) do update set value = excluded.value, updated_at = now()", [raw]);
  try {
    const gz = gzipSync(Buffer.from(raw, 'utf8')).toString('base64');
    const md5 = createHash('md5').update(raw, 'utf8').digest('hex');
    await sql("insert into site_files (name, body, gz, md5, updated_at) values ('closed_places.json', $1, $2, $3, now()) on conflict (name) do update set body=excluded.body, gz=excluded.gz, md5=excluded.md5, updated_at=now()", [raw, gz, md5]);
  } catch {}
}
const placeOf = (site: string, name: string) => /drivhus|oppvarmet/i.test((site || '') + ' ' + (name || '')) ? 'drivhus' : /oslo/i.test(site || '') ? 'oslo' : 'arendal';
async function siteJson(name: string): Promise<any> {
  const r = (await sql('select gz, case when gz is null then body end as body from site_files where name = $1', [name]))[0];
  if (!r) return {};
  return JSON.parse(r.gz ? gunzipSync(Buffer.from(r.gz, 'base64')).toString('utf8') : r.body);
}
// Salus (skyen) kan ikke styres fra Neon-funksjonen: kommandoen legges i salus_queue og utføres av GitHub Actions («Salus sky», mode queue).
async function salusQueue(who: string, value: number, device = 'alle'): Promise<string> {
  await sql("create table if not exists salus_queue (id bigserial primary key, created_at timestamptz not null default now(), device text not null, setpoint real not null, status text not null default 'ny', result text, done_at timestamptz)");
  if (!(value >= 5 && value <= 28)) return '✗ Salus: ' + value + ' °C er utenfor grensen 5-28';
  let dev = 'alle';
  if (device && !/^(alle|\*)$/i.test(device)) {
    const names: string[] = ((await siteJson('salus2.json')).devices || []).map((d: any) => String(d.name || ''));
    const hit = names.find((n) => n.toLowerCase() === String(device).toLowerCase());
    if (!hit) return '✗ Salus: ukjent termostat «' + String(device).slice(0, 30) + '»';
    dev = hit;
  }
  await sql("update salus_queue set status = 'erstattet', done_at = now() where status = 'ny' and device = $1", [dev]);
  await sql('insert into salus_queue (device, setpoint) values ($1, $2)', [dev, value]);
  await sql('create table if not exists ctl_log (ts timestamptz not null default now(), email text, did text, action text, code int, message text)');
  await sql('insert into ctl_log (email, did, action, code, message) values ($1,$2,$3,$4,$5)', [who, 'salus:' + dev, 'kø ' + value, 0, null]);
  return '✓ Salus ' + (dev === 'alle' ? 'alle' : dev) + ' til ' + value + ' °C lagt i kø (utføres av Actions, normalt innen 15 minutter)';
}
// Systemair SAVE (skyen) styres via GitHub Actions: kommandoen legges i systemair_queue og utføres av innsamlingen (hvert kvarter).
const VENT_LABEL: Record<string, string> = { '0': 'Auto', '1': 'Manuell', '2': 'Mange folk', '3': 'Lufting', '5': 'Borte' };
async function ventQueue(who: string, field: string, value: number): Promise<string> {
  await sql("create table if not exists systemair_queue (id bigserial primary key, created_at timestamptz not null default now(), field text not null, value int not null, status text not null default 'ny', result text, done_at timestamptz)");
  let v = value, txt = '';
  if (field === 'mode') { if (!(String(value) in VENT_LABEL)) return '✗ Ventilasjon: ugyldig modus'; txt = 'modus ' + VENT_LABEL[String(value)]; }
  else if (field === 'airflow') { if (![1, 2, 3, 4].includes(value)) return '✗ Ventilasjon: ugyldig luftmengde (1-4)'; txt = 'luftmengde ' + ['', 'Minimum', 'Lav', 'Normal', 'Høy'][value] + ' (virker bare i Manuell)'; }
  else if (field === 'temp') { if (!(value >= 12 && value <= 25)) return '✗ Ventilasjon: tilluft må være 12-25 °C'; v = Math.round(value * 10); txt = 'tilluft ' + value + ' °C'; }
  else return '✗ Ventilasjon: ukjent felt';
  await sql("update systemair_queue set status = 'erstattet', done_at = now() where status = 'ny' and field = $1", [field]);
  await sql('insert into systemair_queue (field, value) values ($1, $2)', [field, v]);
  await sql('create table if not exists ctl_log (ts timestamptz not null default now(), email text, did text, action text, code int, message text)');
  await sql('insert into ctl_log (email, did, action, code, message) values ($1,$2,$3,$4,$5)', [who, 'systemair:' + field, 'kø ' + v, 0, null]);
  return '✓ Ventilasjon ' + txt + ' lagt i kø (utføres av Actions, normalt innen 15 minutter)';
}
async function runScene(scene: string, place: string, who = 'homey-scene', dry = false): Promise<Out> {
  const c = SCENES[scene]?.[place];
  if (!c) return [{ error: 'ukjent scene eller sted' }, 400];
  const res: string[] = [];
  const step = async (txt: string, b: any) => { if (dry) { res.push(txt); return; } const [body, st] = await actDispatch(who, b); res.push((st === 200 ? '✓ ' : '✗ ') + txt + (st === 200 ? '' : ': ' + (body as any).error)); };
  const rooms = ((await siteJson('adax.json')).rooms || []).filter((r: any) => placeOf(r.home, r.name) === place);
  const mts = ((await siteJson('microtemp.json')).thermostats || []).filter((t: any) => t.serial && placeOf(t.site, t.name) === place);
  const lanes: Promise<void>[] = [];
  if (c.sa != null) lanes.push((async () => { if (dry) { res.push('Salus (alle termostater) til ' + c.sa + ' °C, utføres innen 15 min'); return; } try { res.push(await salusQueue(who, c.sa)); } catch (e: any) { res.push('✗ Salus: ' + String(e?.message || e).slice(0, 60)); } })());
  // Varmepumpe Arendal (vannbåren gulvvarme): innstilt vanntemperatur. Kan justeres uten ny deploy i smarthus_cfg 'hp_temp' = {"close":25,"open":40}.
  if (c.hp != null) lanes.push((async () => {
    let v = c.hp;
    try { const o = Number((await sql("select value from smarthus_cfg where key = 'hp_temp'"))[0]?.value?.[scene]); if (Number.isInteger(o) && o >= 20 && o <= 45) v = o; } catch {}
    await step('Varmepumpe til ' + v + ' °C', { act: 'tuya', cmd: 'temp', value: v });
  })());
  if (scene === 'close' ? c.mt != null : c.sched) lanes.push((async () => { for (const t of mts) await step(t.name + (scene === 'close' ? ' til ' + c.mt + ' °C' : ' tilbake til timeplan'), scene === 'close' ? { act: 'microtemp', serial: t.serial, cmd: 'temp', value: c.mt } : { act: 'microtemp', serial: t.serial, cmd: 'schedule' }); })());
  if (c.engo) lanes.push((async () => {
    for (const [dev, nm] of [['engo', 'Gulvvarme gang'], ['engo_kr', 'Gulvvarme Kristians rom'], ['engo_em', 'Gulvvarme Emelies rom']]) {
      if (scene === 'close') await step(`${nm}: ferie (${c.engo.holiday} °C, gulv min ${c.engo.floor} °C)`, { act: 'tuya', dev, cmd: 'holiday', value: c.engo.holiday, floor: c.engo.floor });
      else await step(`${nm}: tilbake til ukeprogram og gulvplan`, { act: 'tuya', dev, cmd: 'program' });
      if (!dry) await sleep(3000);
    }
  })());
  if (!dry) { try { await setClosedPlace(place, scene === 'close', c); } catch {} }
  if (c.vent) lanes.push((async () => { for (const f of ['mode', 'airflow', 'temp']) if (c.vent[f] != null) { if (dry) { res.push('Ventilasjon ' + (f === 'mode' ? 'modus ' + (VENT_LABEL[String(c.vent[f])] || c.vent[f]) : f === 'airflow' ? 'luftmengde ' + ['', 'Minimum', 'Lav', 'Normal', 'Høy'][c.vent[f]] : 'tilluft ' + c.vent[f] + ' °C') + ', utføres innen 15 min'); continue; } try { res.push(await ventQueue(who, f, c.vent[f])); } catch (e: any) { res.push('✗ Ventilasjon: ' + String(e?.message || e).slice(0, 60)); } } })());
  lanes.push((async () => { for (const r of rooms) { const v = typeof c.ax === 'number' ? c.ax : c.ax[r.id]; if (v != null) await step(r.name + ' (Adax) til ' + v + ' °C', { act: 'adax', room: r.id, target: v }); } })());
  lanes.push((async () => {
    if (c.dk != null) await step('Daikin til ' + c.dk + ' °C', { act: 'homey', dev: 'daikin', cmd: 'temp', value: c.dk });
    if (scene === 'close' && c.door) {
      const row = (await sql("select data from homey_readings where kind = 'lock' and name = $1 order by ts desc limit 1", [c.door[1]]))[0]?.data;
      if (!row) res.push('✗ ' + c.door[1] + ': ingen status');
      else if (row.locked !== false) res.push('✓ ' + c.door[1] + ' er allerede låst');
      else if (row.alarm_contact) res.push('✗ ' + c.door[1] + ': hoppet over, døren er åpen');
      else if (dry) res.push('Låse ' + c.door[1]);
      else { const [body, st] = await lockTerrasse(who, false, c.door[0]); res.push((st === 200 ? '✓ lås ' : '✗ lås ') + c.door[1] + (st === 200 ? ' (sendt)' : ': ' + (body as any).error)); }
    }
  })());
  await Promise.all(lanes);
  if (dry) return [{ scene, place, steps: res }, 200];
  return [{ ok: res.every(x => x.startsWith('✓')), scene, place, results: res }, 200];
}

// ---------- Program-fane: tidsplaner, effektvakt, varmepumpe-kalibrering, logg og køer ----------
async function getProgramData() {
  const safeQ = async (q: string, p: unknown[] = []) => { try { return await sql(q, p); } catch { return []; } };
  const cfgs = await safeQ("select key, value, updated_at from smarthus_cfg where key in ('engo_schedule','effektvakt','effektvakt_state')");
  const cmap: Record<string, any> = {};
  for (const r of cfgs) cmap[r.key] = r.value;
  let engo: any = null;
  try { const f = await siteJson('engo_schedule.json'); if (f && f.timers) engo = f; } catch {}
  const calib = await safeQ('select id, ts, hz, amb, t_in, t_out, volt, amp, coalesce(pf, 0.95) as pf, note from hp_calib order by ts desc limit 25');
  const log = await safeQ('select ts, email, did, action, code, message from ctl_log order by ts desc limit 30');
  const salus_queue = await safeQ('select id, created_at, device, setpoint, status, result, done_at from salus_queue order by id desc limit 15');
  const systemair_queue = await safeQ('select id, created_at, field, value, status, result, done_at from systemair_queue order by id desc limit 15');
  return { engo, engo_src: cmap.engo_schedule ? 'program' : 'repo', effektvakt: cmap.effektvakt || null, effektvakt_state: cmap.effektvakt_state || null, calib, log, salus_queue, systemair_queue };
}

async function actProgram(email: string, b: any): Promise<Out> {
  await sql('create table if not exists smarthus_cfg (key text primary key, value jsonb not null, updated_at timestamptz not null default now())');
  await sql('create table if not exists ctl_log (ts timestamptz not null default now(), email text, did text, action text, code int, message text)');
  if (b.act === 'program_engo') {
    // Bare tider, ukedager, gulv min (5–22 °C), komfortnivå, pause og Kristians rom-nattsenking godtas. Enheter, faste verdier og
    // overstyringer kommer alltid fra config/engo_schedule.json (via site_files), aldri fra forespørselen.
    const sc = b.schedule;
    const base: any = await siteJson('engo_schedule.json');
    if (!base || !base.devices || !Array.isArray(base.timers)) return [{ error: 'Grunnplanen (engo_schedule.json) er ikke lastet opp ennå, prøv igjen etter neste innsamling' }, 503];
    if (!sc || !Array.isArray(sc.timers) || !sc.timers.length || sc.timers.length > 12) return [{ error: 'ugyldig tidsplan (1–12 regler)' }, 400];
    const timers: any[] = [];
    for (const t of sc.timers) {
      const tm = String(t?.time || ''), lp = String(t?.loops || '');
      const mn = t?.set?.min_heat_temp_set_f, wf = String(t?.set?.warm_floor ?? 'OFF');
      if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(tm)) return [{ error: 'ugyldig klokkeslett: ' + tm.slice(0, 8) }, 400];
      if (!/^[01]{7}$/.test(lp) || lp === '0000000') return [{ error: 'ugyldige ukedager for ' + tm }, 400];
      if (!Number.isInteger(mn) || mn < 50 || mn > 220) return [{ error: 'gulv min må være 5–22 °C (' + tm + ')' }, 400];
      if (!['OFF', '1', '2', '3', '4', '5'].includes(wf)) return [{ error: 'ugyldig komfortnivå for ' + tm }, 400];
      timers.push({ time: tm, loops: lp, alias: `gulv min ${mn / 10} + komfort ${wf}`, set: { min_heat_temp_set_f: mn, warm_floor: wf } });
    }
    const paused = sc.paused === true;
    const overrides: any = JSON.parse(JSON.stringify(base.overrides || {}));
    const kr = sc.overrides?.[TUYA_ENGO_KR]?.min_heat_temp_set_f?.['120'];
    if (kr != null) {
      if (!Number.isInteger(kr) || kr < 100 || kr > 220) return [{ error: 'Kristians rom nattsenking må være 10–22 °C' }, 400];
      overrides[TUYA_ENGO_KR] = { ...(overrides[TUYA_ENGO_KR] || {}), min_heat_temp_set_f: { '120': kr } };
    }
    // Neon-raden holder bare det Program-fanen kan endre; engo_plan.py slår det sammen med repo-filen.
    const stored = JSON.stringify({ timers, paused, overrides });
    await sql("insert into smarthus_cfg (key, value, updated_at) values ('engo_schedule', $1::jsonb, now()) on conflict (key) do update set value = excluded.value, updated_at = now()", [stored]);
    try {
      const raw = JSON.stringify({ ...base, timers, paused, overrides });
      const gz = gzipSync(Buffer.from(raw, 'utf8')).toString('base64');
      const md5 = createHash('md5').update(raw, 'utf8').digest('hex');
      await sql("insert into site_files (name, body, gz, md5, updated_at) values ('engo_schedule.json', $1, $2, $3, now()) on conflict (name) do update set body=excluded.body, gz=excluded.gz, md5=excluded.md5, updated_at=now()", [raw, gz, md5]);
    } catch {}
    await sql("insert into ctl_log (email, did, action, code, message) values ($1, 'program:engo', $2, 0, null)", [email, paused ? 'pauset' : 'lagret plan (' + timers.length + ' regler)']);
    return [{ ok: true, message: 'Engo-planen er lagret' }, 200];
  }
  if (b.act === 'program_effektvakt') {
    const c = b.config || {};
    const enabled = Boolean(c.enabled);
    const margin_kw = Number(c.margin_kw ?? 0.4);
    const max_kw = c.max_kw === '' || c.max_kw == null ? null : Number(c.max_kw);
    if (!Number.isFinite(margin_kw) || margin_kw < 0 || margin_kw > 5) return [{ error: 'margin må være 0–5 kW' }, 400];
    if (max_kw !== null && (!Number.isFinite(max_kw) || max_kw < 2 || max_kw > 30)) return [{ error: 'maksgrense må være 2–30 kW (eller tom for auto)' }, 400];
    const val = { enabled, site: 'Arendal', margin_kw, max_kw, trinn: [2, 5, 10, 15, 20, 25] };
    await sql("insert into smarthus_cfg (key, value, updated_at) values ('effektvakt', $1::jsonb, now()) on conflict (key) do update set value = excluded.value, updated_at = now()", [JSON.stringify(val)]);
    await sql("insert into ctl_log (email, did, action, code, message) values ($1, 'program:effektvakt', $2, 0, null)", [email, (enabled ? 'på' : 'av') + (max_kw != null ? ' maks ' + max_kw + ' kW' : ' auto')]);
    return [{ ok: true, config: val, message: 'Effekttrinn-vakt lagret' }, 200];
  }
  if (b.act === 'program_calib') {
    const hz = Number(b.hz), amb = Number(b.amb), t_in = Number(b.t_in), volt = Number(b.volt), amp = Number(b.amp);
    const t_out = b.t_out === '' || b.t_out == null ? null : Number(b.t_out);
    const pf = b.pf === '' || b.pf == null ? 0.95 : Number(b.pf);
    const note = String(b.note || '').slice(0, 160) || null;
    if (![hz, amb, t_in, volt, amp, pf].every(Number.isFinite) || hz < 0 || hz > 200 || volt < 150 || volt > 270 || amp < 0 || amp > 40 || pf <= 0 || pf > 1) {
      return [{ error: 'ugyldige kalibreringsverdier' }, 400];
    }
    await sql('create table if not exists hp_calib (id serial primary key, ts timestamptz not null default now(), hz numeric, amb numeric, t_in numeric, t_out numeric, volt numeric, amp numeric, pf numeric default 0.95, note text)');
    const row = (await sql('insert into hp_calib (hz, amb, t_in, t_out, volt, amp, pf, note) values ($1,$2,$3,$4,$5,$6,$7,$8) returning id, ts', [hz, amb, t_in, t_out, volt, amp, pf, note]))[0];
    await sql("insert into ctl_log (email, did, action, code, message) values ($1, 'program:hp_calib', $2, 0, null)", [email, `nytt punkt ${hz} Hz, ${Math.round(volt * amp * pf)} W`]);
    return [{ ok: true, id: row?.id, message: 'Kalibreringspunkt lagret' }, 200];
  }
  if (b.act === 'program_calib_del') {
    const id = Number(b.id);
    if (!Number.isInteger(id) || id <= 0) return [{ error: 'ugyldig id' }, 400];
    await sql('delete from hp_calib where id = $1', [id]);
    await sql("insert into ctl_log (email, did, action, code, message) values ($1, 'program:hp_calib', $2, 0, null)", [email, 'slettet punkt #' + id]);
    return [{ ok: true, message: 'Slettet kalibreringspunkt #' + id }, 200];
  }
  return [{ error: 'ukjent programhandling' }, 400];
}

function cors(req: Request): Record<string, string> {
  const o = req.headers.get('origin') || '';
  const h: Record<string, string> = { 'Access-Control-Allow-Headers': 'authorization, content-type', 'Access-Control-Allow-Methods': 'GET, POST, OPTIONS', 'Vary': 'Origin' };
  if (origins.includes(o)) h['Access-Control-Allow-Origin'] = o;
  return h;
}
const json = (req: Request, body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { ...cors(req), 'content-type': 'application/json', 'cache-control': 'no-store' } });

// Sammenligning uten tidsavhengighet (for push-token).
function safeEq(a: string, b: string): boolean {
  let d = a.length ^ b.length;
  for (let i = 0; i < Math.max(a.length, b.length); i++) d |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  return d === 0;
}

export default {
  async fetch(req: Request) {
    if (req.method === 'OPTIONS') return new Response(null, { status: 204, headers: cors(req) });
    if (req.method !== 'GET' && req.method !== 'POST') return json(req, { error: 'method' }, 405);
    if (req.method === 'POST' && req.headers.get('x-push-token')) {
      // Homey rapporterer låsestatus (kun terrassedøren). Eget token, ikke Google-innlogging.
      const tok = (await sql("select value from ctl_secrets where name = 'HOMEY_PUSH_TOKEN'"))[0]?.value;
      if (!tok || !safeEq(req.headers.get('x-push-token') ?? '', tok)) return json(req, { error: 'unauthorized' }, 401);
      let b: any; try { b = await req.json(); } catch { return json(req, { error: 'ugyldig' }, 400); }
      if (typeof b.scene === 'string' && typeof b.place === 'string') { const [body, st] = await runScene(b.scene, b.place).catch((e: any) => [{ error: 'feil: ' + String(e?.message || e).slice(0, 80) }, 500] as Out); return json(req, body, st); }
      if (typeof b.dev === 'string' && ['a1', 'a3', 'daikin'].includes(b.dev)) {
        await sql('create table if not exists plug_state (did text primary key, name text, on_state boolean, power double precision, ts timestamptz not null default now())');
        const tp = typeof b.temp === 'number' ? b.temp : null, on = typeof b.on === 'boolean' ? b.on : null;
        await sql("insert into plug_state (did, name, on_state, power, ts) values ($1,$2,$3,$4,now()) on conflict (did) do update set name=$2, on_state=$3, power=$4, ts=now()", ['homey:' + b.dev, String(b.status ?? '').slice(0, 40), on, tp]);
        return json(req, { ok: true });
      }
      if (typeof b.locked !== 'boolean') return json(req, { error: 'ugyldig' }, 400);
      await sql('create table if not exists plug_state (did text primary key, name text, on_state boolean, power double precision, ts timestamptz not null default now())');
      const dr = b.door === 'inngang' ? ['inngang', 'Inngangsdør'] : ['terrasse', 'Terrasedør'];
      await sql("insert into plug_state (did, name, on_state, power, ts) values ($2,$3,$1,null,now()) on conflict (did) do update set on_state=$1, ts=now()", [b.locked, dr[0], dr[1]]);
      return json(req, { ok: true });
    }
    const auth = req.headers.get('authorization') || '';
    if (!auth.toLowerCase().startsWith('bearer ')) return json(req, { error: 'unauthorized' }, 401);
    let payload: any;
    try { payload = await verify(auth.slice(7)); } catch { payload = null; }
    if (!payload) return json(req, { error: 'unauthorized' }, 401);
    let email: string | null = typeof payload.email === 'string' ? payload.email.toLowerCase() : null;
    if (!email && payload.sub) email = (await sql('select email from neon_auth."user" where id = $1', [payload.sub]))[0]?.email?.toLowerCase() ?? null;
    if (!email || !allowed.includes(email)) return json(req, { error: 'forbidden' }, 403);
    try {
      if (req.method === 'GET') {
        const q = new URL(req.url).searchParams;
        if (q.get('program')) return json(req, await getProgramData());
        if (q.get('cached')) {
          let rows: any[] = [];
          try { rows = await sql('select did, name, on_state, power, ts from plug_state'); } catch {}
          const plugs: Record<string, unknown> = {};
          for (const r of rows) plugs[r.did] = { name: r.name, on: r.on_state, power: r.power, ts: r.ts };
          return json(req, { plugs });
        }
        return json(req, { plugs: await plugStates(undefined, q.get('did')) });
      }
      let b: any; try { b = await req.json(); } catch { return json(req, { error: 'ugyldig' }, 400); }
      if (typeof b.act === 'string') { const [body, st] = await actDispatch(email, b); return json(req, body, st); }
      // Steng/Åpne fra siden: samme scener som Homey (runScene), preview=true viser bare stegene.
      if (typeof b.scene === 'string' && typeof b.place === 'string') { const [body, st] = await runScene(b.scene, b.place, email, b.preview === true); return json(req, body, st); }
      if (b.lock === 'terrasse' || b.lock === 'inngang') {
        const [body, st] = await lockTerrasse(email, b.unlock === true, b.lock); return json(req, body, st);
      }
      if (typeof b.did !== 'string' || !(b.did in PLUGS) || typeof b.on !== 'boolean') return json(req, { error: 'ugyldig enhet eller verdi' }, 400);
      await sql('create table if not exists ctl_log (ts timestamptz not null default now(), email text, did text, action text, code int, message text)');
      const recent = await sql("select 1 from ctl_log where did = $1 and ts > now() - interval '3 seconds' limit 1", [b.did]);
      if (recent.length) return json(req, { error: 'for raskt, vent noen sekunder' }, 429);
      const res = await setPlug(b.did, b.on);
      await sql('insert into ctl_log (email, did, action, code, message) values ($1,$2,$3,$4,$5)', [email, b.did, b.on ? 'på' : 'av', res.code, res.message]);
      if (res.code !== 0) return json(req, { error: 'Aqara svarte med kode ' + res.code, message: res.message }, 502);
      return json(req, { ok: true, did: b.did, on: b.on });
    } catch (e: any) {
      return json(req, { error: 'feil: ' + String(e?.message || e).slice(0, 80) }, 500);
    }
  },
};
