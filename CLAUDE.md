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

## Språk

Commit-meldinger og annen norsk tekst skrives på bokmål, aldri nynorsk.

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
4. Ikke rør `track.json` eller `latest.json`. Jobben skriver dem selv og fletter inn
   punktet i neste runde (innen ca. 20 minutter), og da blir det båtens posisjon på siden.
5. Commit («Posisjon fra MarineTraffic <tid> UTC»), kjør testene og push som vanlig.
