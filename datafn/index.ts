// Neon Function «data»: leverer dashboardfilene (site_files) til innloggede brukere.
// Filene lagres gzip-komprimert (base64) og sendes komprimert videre; nettleseren pakker dem ut.
// ?since=<tidspunkt> gir bare filer endret etter det tidspunktet (nettleseren har resten i sin egen cache).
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
  const k = (await getKeys()).find(x => x.kid === head.kid) || (await getKeys(true)).find(x => x.kid === head.kid);
  if (!k) return null;
  const key = await crypto.subtle.importKey('jwk', { kty: k.kty, crv: k.crv, x: k.x }, 'Ed25519', false, ['verify']);
  if (!(await crypto.subtle.verify('Ed25519', key, b64u(s), new TextEncoder().encode(h + '.' + p)))) return null;
  if (!payload.exp || payload.exp * 1000 < Date.now()) return null;
  if (payload.iss && new URL(payload.iss).origin !== issuer) return null;
  return payload;
}
async function sql(query: string, params: unknown[] = []) {
  const u = new URL(process.env.DATABASE_URL!);
  const r = await fetch(`https://${u.host}/sql`, {
    method: 'POST', headers: { 'Neon-Connection-String': process.env.DATABASE_URL!, 'content-type': 'application/json' },
    body: JSON.stringify({ query, params }),
  });
  if (!r.ok) throw new Error('sql ' + r.status);
  return ((await r.json()) as any).rows as any[];
}
function cors(req: Request): Record<string, string> {
  const o = req.headers.get('origin') || '';
  const h: Record<string, string> = { 'Access-Control-Allow-Headers': 'authorization, content-type', 'Access-Control-Allow-Methods': 'GET, OPTIONS', 'Vary': 'Origin' };
  if (origins.includes(o)) h['Access-Control-Allow-Origin'] = o;
  return h;
}
const json = (req: Request, body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { ...cors(req), 'content-type': 'application/json', 'cache-control': 'no-store' } });

export default {
  async fetch(req: Request) {
    if (req.method === 'OPTIONS') return new Response(null, { status: 204, headers: cors(req) });
    if (req.method !== 'GET') return json(req, { error: 'method' }, 405);
    const auth = req.headers.get('authorization') || '';
    if (!auth.toLowerCase().startsWith('bearer ')) return json(req, { error: 'unauthorized' }, 401);
    let payload: any; try { payload = await verify(auth.slice(7)); } catch { payload = null; }
    if (!payload) return json(req, { error: 'unauthorized' }, 401);
    let email: string | null = typeof payload.email === 'string' ? payload.email.toLowerCase() : null;
    if (!email && payload.sub) email = (await sql('select email from neon_auth."user" where id = $1', [payload.sub]))[0]?.email?.toLowerCase() ?? null;
    if (!email || !allowed.includes(email)) return json(req, { error: 'forbidden' }, 403);
    const sinceRaw = new URL(req.url).searchParams.get('since');
    const since = sinceRaw && !isNaN(Date.parse(sinceRaw)) ? new Date(sinceRaw).toISOString() : null;
    const rows = await sql(`select name, gz, case when gz is null then body end as body, updated_at from site_files
      where $1::timestamptz is null or updated_at > $1::timestamptz`, [since]);
    const names = (await sql('select name, updated_at from site_files')) as any[];
    const ts = names.reduce((m, r) => (r.updated_at > m ? r.updated_at : m), '');
    const gz: Record<string, string> = {}, files: Record<string, unknown> = {};
    for (const r of rows) {
      if (r.gz) gz[r.name] = r.gz;
      else { try { files[r.name] = JSON.parse(r.body); } catch { /* hopp over ødelagt fil */ } }
    }
    return json(req, { v: 2, ts, since, names: names.map(r => r.name), gz, files });
  },
};
