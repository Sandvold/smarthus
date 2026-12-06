# Retningslinjer for agenter (Smarthus)

Kristoffer jobber med flere agenter (Claude og Antigravity/Gemini) i samme repo, samtidig med seg selv. Svar og kommentarer på norsk.

## Gren: alle jobber rett på `main`
- Ingen egne `dev`-grener (`claude-dev`, `gemini-dev` og lignende finnes ikke). Commit og push rett til `main`. Går noe i stykker, reverterer vi etterpå.
- Kortlevd gren bare for store eller risikable endringer. Merge og slett den samme dag.
- Når Kristoffer har sagt «bygg» eller «publiser»: merk versjonen med en tag (for eksempel `v1.1`).

## Parallelt arbeid
1. **Hent først:** `git pull --rebase --autostash origin main` før du begynner og igjen rett før du committer og pusher.
2. **Én agent per fil om gangen.** To agenter redigerer aldri samme fil samtidig. Er du usikker, hent og les siste commits, eller spør Kristoffer.
3. **Små, hyppige commits** med tydelig melding om hva og hvorfor. Push så snart en bit er ferdig.
4. **Ikke overskriv andres arbeid:** aldri `git push --force`, `git reset --hard` eller `git checkout .` på filer du ikke selv har endret. Ved konflikt: les begge sidene og slå dem sammen.
5. **Hold deg til oppgaven:** ikke formater om eller omstrukturer filer du ikke trenger å røre.
6. **Delte ting** (database, konfigurasjon, innloggingsoppsett, nye pakker): skriv det i commit-meldingen og si fra til Kristoffer, siden det kan kreve nytt bygg eller deploy.
7. **Utgivelser og alt som koster penger eller byggkreditter** (bygg, innsending til butikk, deploy): ikke start uten at Kristoffer sier ja.
8. **Hemmeligheter:** aldri lim inn, les opp eller commit nøkler, tokens, passord eller nøkkelfiler (`.env`, `.p8`, `.jks`, tjenestekontoer).
9. **Verifiser før du sier ferdig:** kjør tester/typesjekk som finnes, sjekk at `git status` er ren og at pushen gikk gjennom (`git ls-remote origin main` mot `git rev-parse HEAD`).

## Prosjektspesifikt (Smarthus)
- **Syntaks- og hurtigsjekk:** `bash scripts/sjekk.sh` (eller med Node på Windows: `vm.Script` på inline `<script>` i `site/index.html` og `node --experimental-strip-types --check ctl/index.ts`).
- **Hva som utløser publisering/kjøring automatisk ved push til `main`:**
  - `site/index.html`, `site/manifest.json`, `site/icon.svg` → publiseres automatisk til GitHub Pages via `.github/workflows/deploy.yml`.
  - `scripts/*` og `config/*` → tas i bruk ved neste kjøring av `.github/workflows/collect.yml` (hvert 15. min fra Homey + cron).
- **Manuell deploy (skjer IKKE automatisk ved push):**
  - `ctl/index.ts` og `datafn/index.ts` kjører som Neon Functions i prosjektet `smarthus` (`raspy-truth-39825178`). Deploy krever eksplisitt ja fra Kristoffer: `neon functions deploy ctl --project-id raspy-truth-39825178 --src ctl/index.ts`.
- **Delte filer som påvirker live drift og fysiske enheter:**
  - Neon-tabeller (`smarthus_cfg`, `ctl_log`, `site_files`, `hp_calib`, `salus_queue`, `systemair_queue` m.fl.), `ctl/index.ts`, `datafn/index.ts`, `.github/workflows/*.yml`, `config/*.json` og `homey/*.js`.
  - **Zaptec:** kun egen lader (`8ee4fdf5-b4f3-4093-980c-09f964153f25`) skal leses eller styres (kontoen ser også naboens lader).
