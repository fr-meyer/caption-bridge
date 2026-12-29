# Choosing captions and speech

## Start source only

Use **Start source only** for one session without translation, terminology
corrections or spoken readback. The microphone and transcription service still
run. **Transcription may incur charges.** An unavailable translation model
does not prevent this choice. All microphone and readiness checks still apply.
The control appears only when the server supports it.

The source text stays visible across reconnects. Stop and export as usual.
Choose **New Session** to leave source-only mode. The browser keeps the
existing speech preference, model and thinking choice. Ordinary **Start**
checks model availability again. A disabled selection stays visible. Refresh
model metadata and explicitly choose an eligible alternative to resume translation.

If Start is waiting for confirmation, the page checks the session state once
after ten seconds. It never sends another Start by itself. If the outcome is
unknown, check the server and microphone status before taking any further
action. Stop remains available for confirmed active sessions.

## Captions only with translation

Choose **Captions only** before pressing **Start**, or open **Settings** during a
session and turn it on there.

Source and translated captions continue. Spoken readback stops, queued speech
is suppressed, and Replay is disabled while the choice is on. Transcription and
translation still use the configured provider; captions-only mode does not make
those services free.

## Keep the choice between sessions

The choice survives **New Session**, browser refresh and connection recovery.
It is stored for this browser and this site. A different browser or site address
has its own choice.

Browser storage contains only a true/false preference. It stores no caption
text, transcript, glossary, audio, credential or provider response for this
setting. If browser storage is unavailable, the choice works in the current page
but may not survive refresh.

## Turn spoken readback on again

Uncheck **Captions only** in Settings, or use the speaker button labelled
**Turn on spoken readback**. Both actions clear the persistent captions-only
choice.

If the browser shows **Enable Audio**, press it to allow playback. Refreshing the
page locks audio again until a new user gesture. Normal temporary mute remains
available after captions-only mode is off.

## Export and rollback

Stopping and exporting a session works normally. Captions-only does not change
the retention policy or automatically save or delete transcripts.

Turn the choice off to return to the normal speech controls. Software rollback
uses the immutable previous release tag as described in [Mac CLI
operations](mac-cli.md); start remains on demand.

Source-only JSON exports mark the session and its rows as `source_only`. A row
with no requested translation is excluded from translation failure counts.
Text exports contain the original text, with incomplete fragments labelled.
Each export reserves its own folder. Collisions within a second use suffixes
such as `-cb0001` and `-cb0002`.

Before downgrading, stop, export and verify the session. Recover unfinished
journals with this version first. Older releases can interpret source-only rows
as failed translations and overwrite same-second recovery exports. Preserve
the journals and confirm a distinct transcript and session ID for every run.
