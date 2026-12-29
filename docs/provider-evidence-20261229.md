# Model selection and live caption readiness · 29 December 2026

This updates the public evidence for [#90](https://github.com/fr-meyer/caption-bridge/issues/90)
and [#96](https://github.com/fr-meyer/caption-bridge/issues/96). It uses public
documentation only. The checks required for the intended account remain open.

## Model identity

Mistral documents three different levels of specificity. The latest alias
can follow a new generation. A major alias follows minor releases within its
generation. Only the major and minor together identify a particular release.
[Model lifecycle](https://docs.mistral.ai/inference/model-lifecycle)

For [Large 4](https://docs.mistral.ai/models/mistral-large-4-0), the IDs
`mistral-large-latest` and `mistral-large-4` can move. A response naming the
second after a request for the first still leaves the minor version unknown.
The catalog needs an explicit association with `mistral-large-4-0` to establish
that release as the current target. Recheck eligibility before a new request.

The [model index](https://docs.mistral.ai/models.md) currently groups the
rolling GLM names with 5.3. The [5.4 card](https://docs.mistral.ai/models/zai-glm-5-4)
lists `zai-glm-5-4`. A newer release alone cannot change the target of a
saved alias. Version 5.4 still needs an execution policy and account evidence
before it can be offered for translation.
The same index records 31 October 2026 as the retirement date for both
`glm-5-2` and `zai-glm-5-2`. Keep either saved ID visible and disabled.

The [reasoning guide](https://docs.mistral.ai/inference/conversations/reasoning)
documents a `max` setting for GLM 5.3 and Flash. CaptionBridge does not send
that setting. The app's High option sends `high` when permitted. Provider
default omits the field, which currently gives Large 4 high reasoning.

## Realtime transcription

**Keep the existing ASR selection. Defer confidential use of Voxtral 3.**
Both [Realtime 3.0](https://docs.mistral.ai/models/voxtral-mini-transcribe-realtime-3-0)
and [Realtime 3.1](https://docs.mistral.ai/models/voxtral-mini-transcribe-realtime-3-1)
are Public Preview. Mistral's [lifecycle policy](https://docs.mistral.ai/inference/model-lifecycle)
excludes both training-data opt-out and zero data retention for this stage.
No customer-specific exception has been established.

The [model index](https://docs.mistral.ai/models.md) lists the rolling
`voxtral-mini-transcribe-realtime-latest` and major
`voxtral-mini-transcribe-realtime-3` with 3.0. The 3.1 entry names
`voxtral-mini-transcribe-realtime-3-1`. Verify the actual target separately.
The index lists 30 April 2027 as the planned retirement date for the February
realtime model. The installed setup has not been switched or requalified.

The [price table](https://docs.mistral.ai/inference/pricing) lists $0.008 per
minute for each preview version. One 12-minute arm at that rate would be
$0.096 before any rounding, retries, translation, speech or tax. The November
baseline and combined estimate are historical. An experiment still requires
current tariffs and a bounded, approved spending plan.

## Account evidence

The [audio limits](https://docs.mistral.ai/studio/audio/specs-and-limits/limits)
and [workspace limits](https://docs.mistral.ai/admin/workspaces/usage-limits)
now agree that ordinary API traffic shares organization limits. Workspace
rules may be stricter. The actual effective allowance also depends on
current use by other workloads.

The remaining checks require dated, redacted evidence for the same intended
organization and workspace. Keep account identifiers and credentials private.

- Confirm advertised model access and each rolling alias's direct target.
- Record effective audio allowance, remaining headroom, concurrent realtime
  connections and maximum session length.
- Confirm actual tariffs, rounding, minimums, failed-attempt charges and credits.
- Identify the selected region, training terms and retention for audio,
  transcript and error data, including WebSocket coverage.

Public listings cannot establish those account facts or live transport
behavior. The [evaluation plan](voxtral3-evaluation-plan.md) remains a design.
No inference, capture, billing change or upgrade was performed for this update.
