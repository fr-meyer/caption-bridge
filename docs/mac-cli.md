# Supported Mac CLI distribution

Caption Bridge is a **repository/CLI** product. Do not install a signed app,
LaunchAgent, login item, cron job, or public listener.

This is the P2 supportability path after P1.4. The accepted product-path bar is
the five-minute exact-candidate run closed in issue #35. A two-hour soak is
optional endurance only.

## Install

1. Clone the private repository and check out the approved commit.
2. Copy `.env.example` to a Mac-local `.env` and set `MISTRAL_API_KEY`. Never
   paste that value into issues, logs, support bundles, or chat.
3. Install PortAudio (`brew install portaudio`) and `uv` 0.12.x.
4. Run `uv sync --frozen` so the repository-local `.venv` exists.
5. Confirm identity: `make identity`.
6. Run software preflight: `make preflight`.
7. Start on demand with `make ctl-start`, then open `http://127.0.0.1:8765`.

Microphone and TCC ownership stay on the Mac process that opens the input.
Grant Microphone permission to that process on first run. Do not copy `.env`
off the Mac.

## Upgrade

1. Record the current SHA and version from `make identity` and the intended
   translation model in an owner-only rollback note. Stop and export any active
   session, then run `make ctl-stop` and confirm `make ctl-status` reports stopped.
2. Fast-forward the checkout to the next reviewed commit. Do not mix local
   source edits into a live runtime tree.
3. Run `uv sync --frozen`.
4. Confirm `make identity` shows the expected package version and git SHA.
5. If this release changes the translation default, inspect the Mac-local `MISTRAL_TRANSLATE_MODEL` setting. An existing value overrides the code default. Record its previous value in an owner-only rollback note, then deliberately keep, change, or remove that setting according to the approved release choice; do not print or copy the API key.
6. Start only when needed and verify the model shown before Start matches the release choice.

## Rollback

Use the last working **installed SHA and configuration** from the rollback
note. The recorded Mac installation for the post-v0.6.0 candidate is
`c974db56d84ef307fa023d0053c7d65d6d7fd524` (v0.6.0). The older Mac fallback
is `a746f9aff65ee40ff3943d1137127378e744fae2`. The published v0.5.0 tag points
to a different commit, `39ecd3e7e6eafd367877eff3b0a0ef878a17b127`. Confirm the
actual local versions before switching. Keep the fallback checkout intact.

1. While still running the newer version, stop and export the active session.
   Recover unfinished journals with this version. Older builds can mislabel
   [source-only captions](captions-only.md#export-and-rollback) and overwrite
   recovery exports created in the same second.
2. For every session being recovered, verify a separate folder with both
   `transcript.txt` and `transcript.json`. Match each JSON session ID to its
   journal and check that the text is present. A partial folder or a single
   success notice cannot confirm that every journal was recovered. If a file
   is missing, preserve the journals, fix the export problem and retry before
   downgrading. Keep all transcripts and journals private.

   If the transcript was saved but the journal update failed, use **Retry
   Recovery Export** before stopping the service. The running service remembers
   that folder and retries just the journal update if both files are present.
   If either file is missing, it writes a new pair in a separate folder.
   A full service restart loses the in-memory folder reference. An unmarked
   journal may then export again. Compare JSON session IDs and keep both copies
   until you have verified the saved transcript.
3. Run `make ctl-stop` and confirm `make ctl-status` reports stopped. Use the
   preserved installation or check out the recorded SHA in a separate clean
   tree and run `uv sync --frozen` there. Keep existing exports and archives.
4. Restore the prior local `MISTRAL_TRANSLATE_MODEL` override, including its
   absence if previously unset. Verify `make identity` and `make preflight`.
   Start on demand and confirm the displayed model before starting a session.

## Uninstall

1. `make ctl-stop` and confirm the controller is stopped.
2. Remove the repository checkout if it is no longer needed.
3. Optionally delete owner-only runtime state and logs:
   `~/Library/Caches/CaptionBridge` and `~/Library/Logs/CaptionBridge`.
4. Do not delete unrelated browsers, TCC grants for other apps, or other
   repositories.

## Support bundle

When something fails, collect only aggregate diagnostics:

```bash
make support-bundle
```

The bundle contains package/git identity, software preflight, controller
state without filesystem paths, and content-free reliability aggregates.
It must not contain captions, translations, provider bodies, credentials,
environment values, or local paths.

## Accessibility and browser notes

Current supported operator browser is Chromium/Chrome against the loopback
UI. Safari should load the same loopback page but is not the acceptance
browser.

Keyboard-only use: Start, Stop, Export, New Session, and settings controls
are native buttons/selects. Icon-only controls now have accessible names.
Status and provider notices use `role="status"`.

Visual: respect `prefers-reduced-motion`. Focusable controls use a visible
`:focus-visible` outline. Do not rely on color alone for Ready vs blocked.

Screen-reader semantics remain a follow-up audit if a second operator who
depends on VoiceOver is onboarded. Do not treat this document as a complete
WCAG certification.

## Non-goals

- LaunchAgent or automatic startup
- signed/notarized `.app`
- issue #13 provider work
- public bind
- treating merged-to-`dev` as released
