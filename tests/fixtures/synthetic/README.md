# Synthetic fixtures

Everything in this folder is HAND-WRITTEN for parser/logic tests and is NOT
real agency data. Filenames carry `SYNTHETIC`. Parsers whose only fixtures are
synthetic are marked `validated: synthetic_fixture` in `config/events.yaml`
and are NOT armed for production release polling until a real capture is
added to `tests/fixtures/<agency>/` with a test.

Why: this cloud build environment is blocked by BLS's bot policy (see
`../bls/bls_ics_403_access_denied.html`) and the BLS API daily threshold was
already used by the shared egress IP (`../bls/bls_api_threshold_reached.json`).
Real BLS captures must be taken on the Mac Studio with a contact User-Agent.
