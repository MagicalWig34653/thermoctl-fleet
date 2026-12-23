"""Protocol version of the fleet contract.

Independent of the version numbers of the two images (`fleet`, `agent`) and of the
controlled `thermoctl` itself. Section 18.2's "a number that increases with every
change to the models" is read **literally** (project owner decision, 2026-09-26,
see docs/specification.md 18.2 and protocol/registration.py): any change to a
model in this package bumps it, including a purely additive, backward-compatible
one -- a wholly new model counts as a change to "the models" too. The agent does
not send it separately in the heartbeat; here it serves exclusively to coordinate
between the two packages of this repository and future compatibility checks.
"""

# 2: adds the P4.2b registration models (RegistrationAccepted, TokenChallenge,
# TokenRequest, TokenIssued) -- see protocol/registration.py and the project
# owner's 2026-09-26 decision recorded there and in docs/specification.md 18.2.
# 3: adds `protocol.commands.Command.protocol_version` (P5.1, section 18.2:
# "The agent rejects commands of a newer version it does not know ...
# reports that as a result, and keeps running") -- a `Command` must carry the
# protocol version it was created under so the agent has something to reject
# against; see protocol/commands.py and docs/STATUS.md's P5.1 section.
# 4: adds `protocol.commands.LogExcerpt` (P5.3a, sections 6, 7, 21.5) -- the
# `fetch_logs` upload body (already-filtered lines, a dropped-line count,
# source, capture time). A wholly new model counts as "a change to the
# models" too, per the project owner's 2026-09-26 literal reading of this
# rule (see above) -- see protocol/commands.py and docs/STATUS.md's P5.3a
# section.
# 5: adds `protocol.backups` (`BackupKind`, `BackupUploadAccepted`) for
# `POST /v1/backups` (P5.5a, section 15.1/15.2) -- a wholly new module
# counts as a change to "the models" too, per this file's own opening
# paragraph. Originally also numbered 4 (developed in parallel with P5.3a's
# own `LogExcerpt` addition above) -- re-numbered to 5 when the two
# branches were merged, since both cannot occupy the same version number.
# 6: adds `protocol.diagnostics` (`DiagnosticBundleUploadAccepted`) for
# `POST /v1/commands/{id}/bundle` (P5.3b, sections 15.1, 21.5) -- a wholly
# new module, same "counts as a change to the models" reading as every
# prior bump above.
# 7: adds `protocol.registration.RegistrationRequest.age_recipient` and the
# wholly new `protocol.restore` module (`AgeRecipientReport`,
# `PendingRestore`, `RestoreResult`) for P5.5b (section 15.2/15.3's
# "Decided afterward" paragraph, 2026-09-28: the device generates its own
# age key pair and registers only the public recipient). An additive field
# on an existing model counts as "a change to the models" too, per this
# file's own opening paragraph's literal reading -- see
# `protocol/registration.py` and `protocol/restore.py`.
# 8: adds `protocol.desired_state.DesiredStateEvent` and
# `DesiredStateOutcomeReport` (P5.4b, section 13) -- the SSE `desired_state`
# event payload and the `POST /v1/desired-state/result` report body. Both
# wholly new models, same "counts as a change to the models" reading as
# every prior bump above; see `protocol/desired_state.py` and
# `docs/STATUS.md`'s P5.4b section.
# 9: adds `protocol.heartbeat.PerDeviceState` and
# `DeviceState.per_device` (P6.3, section 12's "Decided afterward",
# 2026-10-01: "Battery and signal per device may be transmitted ..."). A
# wholly new model plus an additive field on an existing one -- same
# "counts as a change to the models" reading as every prior bump above; see
# `protocol/heartbeat.py` and `docs/STATUS.md`'s P6.3 section.
# 10: adds `protocol.heartbeat.FleetPathReport`/`Heartbeat.fleet_path` and the
# optional `fallback_*` fields of `protocol.registration.AgentRegistrationFile`
# (card B307C101: two independent fleet addresses, main and fallback path). An
# additive model plus additive fields -- same "counts as a change to the
# models" reading as every prior bump above.
# 11: adds `protocol.desired_state.Z2mExternalConfig` and
# `DesiredState.z2m_external` (card 8B15C424: gateway configuration for an
# external Zigbee2MQTT instance, distributed through the desired state; no
# password, only the reference to a local secret file). A wholly new model
# plus an additive field -- same "counts as a change to the models" reading as
# every prior bump above.
# 12: adds `protocol.external` (card 6ADE9278, step 1: external thermoctl
# instances, for example the Home Assistant add-on): `ExternalPairRequest`,
# `ExternalPairAccepted`, `ExternalStatusReport`. Wholly new models, same
# "counts as a change to the models" reading as every prior bump above.
# 13: adds `protocol.external.ExternalBackupRequestState` and
# `ExternalBackupAccepted` (card 6ADE9278, step 2: encrypted backups of an
# external instance). Wholly new models, same "counts as a change to the
# models" reading as every prior bump above.
# 14: adds `protocol.heartbeat.StorageMedium`, `StorageReport` and
# `Heartbeat.storage` (card 027AE586: eMMC wear values as telemetry). A wholly
# new model plus an additive field, absent from older agents -- same "counts as
# a change to the models" reading as every prior bump above. The fill level of
# `data` and staging (`data_free_percent`, `staging_used_bytes`) joined the
# model before version 14 was merged, so it is part of 14, not 15.
# 15: `Heartbeat.control`/`devices` and every value the agent may fail to read
# (thermoctl version/mode, last decision, battery, signal, system values) are
# optional (card 0DC50CB8: the agent really sends heartbeats; an unreachable
# thermoctl must not be filled with invented numbers). Fleet is upgraded
# before the agents -- an older fleet rejects a `null` with 422.
# 16: adds the restricted shell to `protocol.maintenance` (card 068303EB, owner
# decision 2026-12-03, question 9): `ToolClass.SHELL`, `MaintenanceTool.SHELL`,
# `MaintenanceRequest.command` and `ShellOutput`. Additive; an older agent drops
# a shell request it cannot parse (the MCP call times out), nothing runs. Fleet
# is upgraded before the agents, as for every bump.
# 17: adds the control probe to `protocol.maintenance` (card E5305D78, owner
# decision 10): `ToolClass.FIX`, `MaintenanceTool.CONTROL_PROBE` and
# `CONTROL_PROBE_STATUS`, `MaintenanceRequest.output`, `ControlProbeOutput`,
# `ControlProbeStatusOutput`. Additive; an older agent refuses a grant naming
# `fix` (bad_signature) and drops a probe request it cannot parse -- which is
# why the probe has a grant kind of its own instead of joining the default one.
# 18: `protocol.registration.AgentRegistrationFile` loses
# `certificate_fingerprint` and `fallback_certificate_fingerprint` (card
# CC44B661, owner decision 2026-12-23: no certificate pinning). Nothing on the
# wire changes. A new agent ignores the fields in an older file; an agent below
# 18 refuses a file without them, so a card needs an image with an agent from 18.
PROTOCOL_VERSION = 18
