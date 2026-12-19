# Arbeidsreglar for Claude i dette repoet

## Testar

Køyr heile pakken før kvar commit:

    bash tests/run.sh

Han treng Python 3.10+, playwright med Chromium, cryptography og Pillow. På Christer sin Mac
ligg dei i `~/.venvs/sorlandet`.

## Push

Når du har committa og alle testane er grøne, push sjølv:

    git pull --rebase && git push

Er éin eller fleire testar raude, skal du ikkje pushe. Sei frå kva som feila.

Unntak: en commit som bare legger til punkter i `data/recovered.json` (posisjon fra
MarineTraffic-skjermbilde, se under) trenger ikke hele testpakken. Der holder sjekken i
steg 5 nedenfor, så posisjonen kommer raskt ut. Endres noen annen fil i samme commit,
gjelder hovedregelen.

## Språk

Commit-meldinger og annen norsk tekst skrives på bokmål, aldri nynorsk. Svar Christer på
bokmål, også i skyøkter fra telefonen.

## Posisjon fra MarineTraffic-skjermbilde

Når Christer limer inn et skjermbilde av fartøykortet til Sørlandet fra MarineTraffic
(fanen «Current position»), skal posisjonen legges inn for hånd:

1. Les av «Data received» (tidspunkt i UTC), koordinatene, kurs og fart. Bruk tidspunktet
   fra «Data received», ikke tidspunktet skjermbildet ble tatt eller limt inn.
   Den grå boksen med koordinater nede i hjørnet av kartet er musepekeren, ikke båten.
2. `git pull --rebase`, og legg punktet til i `data/recovered.json` under `points`:
   `{"t": "2026-12-19T11:07:00Z", "lat": 11.2067, "lon": -25.9683, "sog": 7.0, "cog": 183, "by": "marinetraffic"}`
   Sør og vest er negative tall. Sorter `points` på `t`.
3. Rimelighetssjekk mot siste punkt i `data/latest.json`: avstand delt på tid skal gi en
   fart som passer med farten på kortet. Spør før du committer hvis det ikke stemmer.
4. Ikke rør `track.json` eller `latest.json`. Jobben skriver dem selv. En push som endrer
   `data/recovered.json` starter `.github/workflows/fast-publish.yml`, som avbryter runden
   som går og starter en ny. Da er punktet båtens posisjon på siden etter noen minutter.
5. Sjekk før commit, i stedet for hele testpakken:

       python3 -c "import json; d=json.load(open('data/recovered.json')); assert all(-90<=p['lat']<=90 and -180<=p['lon']<=180 and p['t'].endswith('Z') for p in d['points'])" && git diff --stat

   Diffen skal bare vise `data/recovered.json`, og bare de nye linjene (filen har innrykk 1).
   Commit («Posisjon fra MarineTraffic <tid> UTC») og push.
6. Endringen må havne på `main`, for det er bare `main` jobben og siden leser. En skyøkt
   (Claude Code fra telefonen eller claude.ai/code) står på en egen `claude/...`-gren.
   Push derfor rett til main:

       git pull --rebase origin main && git push origin HEAD:main

   Ikke lag pull request for dette. Blir push til main avvist, eller kan ikke testene
   kjøres (for eksempel fordi Playwright eller Chromium mangler), si det rett ut til
   Christer i stedet for å late som det er gjort.
7. Fortell Christer kort hvilken posisjon og hvilket tidspunkt du leste av, og at den
   vises i appen om noen minutter.
