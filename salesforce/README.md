# Salesforce side — the masking button

The two halves of the org-side integration: `apex/` holds
`MassMaskingController`, and `lwc/massMasking/` holds the button that
calls it.

Apex for the masking integration. `MassMaskingController` reads the
candidate's Phone / Email off the related Contact and sends them to
`POST /mask/batch` alongside each Job Applicant Id, so the service does not
have to infer them.

## You cannot edit this in production

Salesforce does not allow Apex to be created or edited in a production org —
Setup → Apex Classes is read-only there and the Developer Console refuses to
save. Apex must be authored in a sandbox or Dev org and **deployed**, and a
production deploy runs tests and requires ≥75% coverage. That is why
`MassMaskingControllerTest.cls` exists.

## 1. Named Credential (do this first)

Setup → Named Credentials → New Legacy:

| Field | Value |
|---|---|
| Label / Name | `Resume_Masking_Service` |
| URL | the service base URL (no trailing slash, no `/mask`) |
| Identity Type | Named Principal |
| Authentication Protocol | No Authentication |
| Generate Authorization Header | **unchecked** |
| Custom header | Name `X-API-Key`, Value = `MASK_API_KEY` |

The custom header is the point: it keeps the key out of visible metadata, so
it never appears in this class, in Flow config, or in a change set. The class
targets `callout:Resume_Masking_Service/mask/batch`, so it needs no Remote Site
Setting and no hardcoded host.

A 401 reported against every record in a chunk means this header is missing or
wrong — that is the first thing to check.

## 2. Deploy

Sandbox first, then production. With the Salesforce CLI (`sf`):

```bash
# sandbox
sf project deploy start -d salesforce/apex -o <sandbox-alias>
sf apex run test -o <sandbox-alias> -n MassMaskingControllerTest -w 10 -y

# production — runs the tests as part of the deploy
sf project deploy start -d salesforce/apex -o <prod-alias> -l RunSpecifiedTests -t MassMaskingControllerTest
```

Add `--dry-run` to validate against production without committing. If you'd
rather not use the CLI, deploy the same two classes by change set from the
sandbox.

## 3. What the LWC calls

| Method | Use |
|---|---|
| `generatemassmasking(List<String> ids)` | What the button actually calls. Returns the ids, org URL and username the page needs. |
| `getJobApplicants(String jobId)` | Unchanged. |
| `maskSelected(List<String> ids)` | Synchronous, returns a `MaskOutcome` per record. Capped at 10 records. No longer called by the LWC. |
| `enqueueMasking(List<String> ids)` | Background (Queueable, chained). No per-record return. No longer called by the LWC — see below. |

The 10-record cap on `maskSelected` is Salesforce's **120 seconds of
cumulative callout time per transaction**, not the service's batch limit (which
is 200). Each resume costs the service a fetch, an optional LibreOffice
conversion, a redact and an upload, so a synchronous run has to stay small.
`enqueueMasking` sidesteps it because every Queueable execution gets its own
120s budget; it processes 10 per execution and chains until done.

`enqueueMasking` returns no results, which matters less than it looks: on
success the service uploads the masked PDF back onto the Job Applicant as a new
`ContentVersion`, so the outcome is visible on the record. Failures are logged
at `ERROR`.

## 4. The button always opens the page

`massMasking.js` used to branch on the size of the selection: ten or fewer
opened the masking page, more than ten called `enqueueMasking` instead. That
branch was the reported fault — over ten applicants the resumes came back
masked, but the browser stayed on Salesforce, and the copies carried the
watermark settings compiled into the Apex class rather than the ones chosen on
the page.

`handleMassMasking()` now calls `launchDirectMasking()` for any count. The page
sends the selection to `POST /mask/batch` in chunks of ten, and the service
queues anything past `MASK_MAX_CONCURRENT` rather than dropping it, so a
selection of 200 is the page's business and the queue's — not the button's.

`enqueueMasking` and `maskSelected` are left in place. Nothing calls them now,
but they are a working Apex path to the same service, and removing them would
mean a production deploy to get them back.

### Deploying the bundle

```bash
sf project deploy start -d salesforce/lwc -o <sandbox-alias>
sf project deploy start -d salesforce/lwc -o <prod-alias>
```

There is no way to paste this one in. An LWC cannot be edited in the
Salesforce UI the way Apex can be edited in a sandbox: the Developer Console
does not open Lightning Web Components at all, and Setup → Lightning
Components is a read-only list. A change set from a sandbox, the CLI above, or
VS Code with the Salesforce extensions are the ways in. (Aura components *are*
editable in the Developer Console — the three `JobConsole_*` consoles in this
org are Aura, which is why those can be pasted.)

Nothing is baked into the bundle except `BASE_URL` at the top of
`massMasking.js`, which is the only line to change if the service moves.

## 5. Launch tokens (deploy Apex + LWC, then turn enforcement on)

The masking page used to have the service's `MASK_API_KEY` written into it, and
the page is served to anyone who loads its URL — so anyone could read the key
and, for example, replace any client's watermark. The page now gets a
short-lived token scoped to the selected Job Applicants instead, sent as
`X-Page-Token`.

`generatemassmasking()` asks the service for that token server-to-server
(`POST callout:Resume_Masking_Service/page/launch-token`, authenticated by the
Named Credential's `X-API-Key`), and the LWC appends it to the page URL as
`pt`. Until this Apex and LWC are deployed, the service mints a token itself
when the page loads, so nothing breaks — but that fallback is open to anyone
who loads the URL. After deploying both:

1. Mask one selection from Salesforce and check that the page URL carries `&pt=`.
2. Set `MASK_PAGE_REQUIRE_LAUNCH_TOKEN=1` on the service (Railway). From then
   on the page and `/popup` only open from the Salesforce button.

## 6. Known gap in the test class

`MassMaskingControllerTest` does no DML, because `SCSCHAMPS__Job_Applicant__c`
is a managed-package object whose required fields cannot be known from outside
the org — a fixture inserting one would be a guess that could block the deploy.

Once you have confirmed those required fields, add a test that inserts a
Contact (name + phone + email) and a Job Applicant pointing at it, then asserts
`collectPii()` returns all three in `maskStrings`. That is the one branch the
synthetic-Id tests cannot reach, since it needs a row to come back from the
query.
